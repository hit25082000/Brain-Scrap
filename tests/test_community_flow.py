"""First-run acceptance with only temporary, synthetic sources."""
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient
from brain_scrap import CapturePipeline, SettingsStore, JobStore
from brain_scrap.secrets import SecretStore
from brain_scrap.desktop.server import create_app

TEXT = ("Para organizar o jardim, meça a umidade do solo antes de irrigar. "
        "Registre a temperatura, a luz disponível e o crescimento semanal das mudas no caderno de campo. "
        "Separe os vasos conforme a necessidade de cada espécie e verifique a drenagem.")
LINK = "https://example.org/horta"

@pytest.fixture
def isolated(tmp_path, monkeypatch):
    attempts = []
    connect, spawn = socket.socket.connect, subprocess.Popen
    def check_connect(sock, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1","::1"):
            attempts.append("external socket")
            raise AssertionError("External traffic disabled")
        return connect(sock,address)
    def check_spawn(args, *a, **kw):
        if "codex" in str(args[0]).lower():
            attempts.append("codex")
            raise AssertionError("Codex disabled")
        return spawn(args,*a,**kw)
    monkeypatch.setattr(socket.socket,"connect",check_connect)
    monkeypatch.setattr(subprocess,"Popen",check_spawn)
    store, secrets, jobs = SettingsStore(tmp_path), SecretStore(tmp_path), JobStore(tmp_path)
    pipeline = CapturePipeline(store, secrets, jobs)
    try:
        yield create_app(pipeline,store,secrets,jobs), jobs
    finally:
        pipeline.shutdown()
        assert not attempts

def completed(jobs, response):
    assert response.status_code == 200
    for _ in range(500):
        job = jobs.get_job(response.json()["id"])
        if job.status.value=="completed":
            return job
        assert job.status.value!="failed",job.error
        time.sleep(.04)
    pytest.fail("Capture timed out")

def test_capture_to_note_and_duplicate(isolated, tmp_path):
    app, jobs = isolated
    with TestClient(app,client=("127.0.0.1",50000),base_url="http://127.0.0.1:18765") as client:
        settings = client.get("/api/settings").json()["settings"]
        assert settings["obsidian"]["duplicate_policy"]=="skip"
        body = dict(url=LINK,title="Caderno da horta",text=TEXT)
        response = client.post("/api/capture-visible-page",json=body)
        job = completed(jobs,response)
        file = Path(job.saved_path)
        assert file.is_relative_to(tmp_path/"Notas"/"Domain")
        raw = file.read_text(encoding="utf-8")
        assert LINK in raw and TEXT[:60] in raw and job.confidence_label
        duplicate = completed(jobs,client.post("/api/capture-visible-page",json=body))
        assert duplicate.saved_path==job.saved_path and file.read_text(encoding="utf-8")==raw
        result = client.post("/api/jobs/"+job.id+"/test",json={"action":"Reguei um vaso","result":"O solo ficou úmido"})
        assert result.status_code == 200
        assert "O solo ficou úmido" in file.read_text(encoding="utf-8")
        source = tmp_path/"experimento.txt"
        source.write_text(TEXT,encoding="utf8")
        saved = completed(jobs,client.post("/api/capture-file",json={"path":str(source)}))
        raw = Path(saved.saved_path).read_text(encoding="utf8")
        assert source.name in raw and TEXT[:60] in raw
        assert client.get("/speciality-audition").status_code==200
        from uuid import uuid4
        quick = client.post("/api/quick-notes",json={"id":str(uuid4()), "body":"Regar os vasos cedo."})
        assert quick.status_code == 201 and quick.json()["analysis_status"] == "disabled"

@pytest.mark.skipif(os.getenv("BRAIN_TEST_DESKTOP")!="1",reason="Edge opt-in")
def test_first_use_keyboard_error_and_delete(isolated,tmp_path):
    import uvicorn
    from playwright.sync_api import sync_playwright, expect
    app,jobs=isolated
    server=uvicorn.Server(uvicorn.Config(app,log_level="error",timeout_graceful_shutdown=1))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        base="http://127.0.0.1:"+str(sock.getsockname()[1])
        thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        try:
            for _ in range(300):
                if server.started:break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                browser=pw.chromium.launch(channel="msedge",headless=True)
                page=browser.new_page(viewport={"width":360,"height":760})
                errors=[]
                page.on("pageerror",lambda exc:errors.append(str(exc)))
                page.route("**/api/jobs",lambda r:r.fulfill(status=500,json={"detail":"Teste de recuperação"}),times=1)
                page.goto(base)
                expect(page.locator("#reload")).to_be_visible()
                page.locator("#reload").press("Enter")
                expect(page.locator("#jobs .empty")).to_contain_text("Nenhuma captura")
                expect(page.locator("#destination")).to_contain_text("Nota sem IA")
                def checkpoint(name):
                    if folder:=os.getenv("BRAIN_PROOF"):
                        page.screenshot(path=str(Path(folder)/(name+".png")),full_page=True)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
                checkpoint("vazio")
                page.locator("#change-folder").press("Enter")
                expect(page.locator('[name="obsidian.vault_path"]')).to_be_focused()
                checkpoint("configuracoes")
                page.locator('[data-tab="activity"]').click()
                page.locator("#open-menu").press("Enter")
                expect(page.locator("#menu-url")).to_be_focused()
                page.keyboard.press("Escape")
                expect(page.locator("#open-menu")).to_be_focused()
                page.locator(".file-capture summary").press("Enter")
                path=tmp_path/"experimento.txt"
                field=page.locator("#file-path")
                field.fill(str(path))
                field.press("Enter")
                expect(page.locator("#notice")).to_contain_text("Arquivo não encontrado")
                assert field.input_value()==str(path)
                path.write_text(TEXT,encoding="utf8")
                field.press("Enter")
                expect(page.locator(".job")).to_contain_text("Concluída",timeout=20000)
                checkpoint("captura")
                note=Path(jobs.list_jobs()[0].saved_path)
                page.once("dialog",lambda dialog:dialog.dismiss())
                page.locator("[data-delete]").press("Enter")
                expect(page.locator(".job")).to_have_count(1)
                page.once("dialog",lambda dialog:dialog.accept())
                page.locator("[data-delete]").press("Enter")
                expect(page.locator(".job")).to_have_count(0)
                assert note.exists() and not errors
                page.goto(base+"/speciality-audition")
                expect(page.locator("h1")).to_contain_text("Biblioteca")
                checkpoint("biblioteca")
                browser.close()
        finally:
            server.should_exit=True
            thread.join(timeout=6)

