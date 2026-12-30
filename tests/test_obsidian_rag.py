"""Unit tests for the on-demand hybrid Obsidian vault RAG engine."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from urllib.parse import quote

import numpy as np
import pytest

from brain_scrap.obsidian_rag import (
    DEFAULT_EMBEDDING_MODEL,
    ObsidianVaultRAG,
    chunk_markdown,
    default_vault_rag_db_path,
    extract_note_dates,
    extract_note_links,
    parse_markdown_note,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_topic_embedder(calls: list[list[str]] | None = None):
    """Deterministic 4-dim semantic embedder mapping concepts to orthogonal axes."""

    def embed_fn(texts: list[str]) -> list[np.ndarray]:
        if calls is not None:
            calls.append(list(texts))
        vectors: list[np.ndarray] = []
        for raw in texts:
            lower = raw.casefold()
            vec = np.zeros(4, dtype=np.float32)
            # Axis 0: feline / pets concept (semantically links "felinos" <-> "gatos")
            if any(k in lower for k in ("felino", "gato", "mia", "bichano")):
                vec[0] += 1.0
            # Axis 1: finance / budget concept
            if any(k in lower for k in ("orçamento", "orcamento", "despesa", "receita", "caixa", "financeiro")):
                vec[1] += 1.0
            # Axis 2: software architecture / caching concept
            if any(k in lower for k in ("arquitetura", "cache", "redis", "latência", "latencia", "banco")):
                vec[2] += 1.0
            # Axis 3: meetings / strategy concept
            if any(k in lower for k in ("reunião", "reuniao", "ata", "roadmap", "estratégia", "estrategia")):
                vec[3] += 1.0
            if float(np.linalg.norm(vec)) == 0.0:
                vec[3] = 0.01
            vectors.append(vec)
        return vectors

    return embed_fn


def test_vault_scan_ignores_hidden_and_handles_unicode_empty_and_invalid_utf8(tmp_path: Path):
    vault = tmp_path / "Meu Vault"
    db_path = tmp_path / "vault_rag.db"

    # Ignored directories and files
    _write(vault / ".obsidian" / "workspace.md", "# Ignorado Obsidian")
    _write(vault / ".smart-env" / "meta.md", "# Ignorado SmartEnv")
    _write(vault / ".git" / "COMMIT_EDITMSG.md", "# Ignorado Git")
    _write(vault / ".trash" / "old.md", "# Ignorado Trash")
    _write(vault / "node_modules" / "pkg" / "README.md", "# Ignorado Node")
    _write(vault / "Domain" / ".hidden.md", "# Ignorado Hidden")
    _write(vault / "Domain" / "conversa.chat.md", "# Ignorado Chat")

    # Valid notes across Domain/, Projects/, Ω/
    _write(vault / "Domain" / "Guia.md", "# Guia Principal\nConteúdo útil sobre sistemas.")
    _write(vault / "Projects" / "Alpha.md", "# Projeto Alpha\nDetalhes técnicos.")
    _write(vault / "Ω" / "Filosofia.md", "# Reflexões\nNotas profundas na pasta Omega.")

    # Empty file and invalid UTF-8 file
    empty_file = vault / "Domain" / "Vazia.md"
    empty_file.parent.mkdir(parents=True, exist_ok=True)
    empty_file.write_bytes(b"")

    broken_utf8 = vault / "Domain" / "Binario.md"
    broken_utf8.write_bytes(b"# Nota com Bytes\nTexto valido \xff\xfe fim do trecho.")

    with ObsidianVaultRAG(vault, db_path=db_path, api_key="") as rag:
        stats = rag.sync_index(embed=False)
        assert stats.scanned_files == 5
        assert stats.added_files == 5
        assert stats.total_notes == 5

        indexed_paths = {
            row["path"] for row in rag._conn.execute("SELECT path FROM files").fetchall()
        }
        assert indexed_paths == {
            "Domain/Guia.md",
            "Projects/Alpha.md",
            "Ω/Filosofia.md",
            "Domain/Vazia.md",
            "Domain/Binario.md",
        }

        res = rag.search("Omega", limit=5, sync=False)
        assert len(res.hits) == 1
        assert res.hits[0].path == "Ω/Filosofia.md"
        assert res.hits[0].obsidian_uri == (
            f"obsidian://open?vault={quote('Meu Vault', safe='')}&file={quote('Ω/Filosofia', safe='')}"
        )


def test_frontmatter_inline_tags_and_semantic_heading_chunking():
    md = """---
title: Arquitetura do Sistema
tags:
  - "#backend"
  - performance/cache
aliases:
  - ArchDoc
  - Sistema Core
---
Introdução geral com #arquitetura e `#nao_tag_inline`.

```python
#nao_tag_bloco
## Heading falso dentro de codigo
def run():
    pass
```

# Arquitetura
Visão de alto nível do serviço #distribuido.

## Cache
Camada de cache em memória com Redis.

### Invalidação
Estratégias de TTL e invalidação explícita.

#### Detalhe fino
Chaves versionadas evitam race conditions.

## Banco de Dados
SQLite com WAL habilitado.
"""
    parsed = parse_markdown_note(md, fallback_title="fallback")
    assert parsed.title == "Arquitetura do Sistema"
    assert parsed.aliases == ["ArchDoc", "Sistema Core"]
    assert "backend" in parsed.tags
    assert "performance/cache" in parsed.tags
    assert "arquitetura" in parsed.tags
    assert "distribuido" in parsed.tags
    assert "nao_tag_inline" not in parsed.tags
    assert "nao_tag_bloco" not in parsed.tags
    assert "Heading falso dentro de codigo" not in parsed.headings

    chunks = chunk_markdown(parsed.body)
    headings = [c.heading for c in chunks]
    assert "" in headings
    assert "Arquitetura" in headings
    assert "Arquitetura > Cache" in headings
    assert "Arquitetura > Cache > Invalidação" in headings
    assert "Arquitetura > Cache > Invalidação > Detalhe fino" in headings
    assert "Arquitetura > Banco de Dados" in headings

    # Invalid YAML falls back gracefully to H1 title
    broken_yaml = "---\ntitle: [unclosed\n---\n# Titulo Recuperado\nCorpo normal #ok\n"
    parsed_broken = parse_markdown_note(broken_yaml, fallback_title="stem")
    assert parsed_broken.title == "Titulo Recuperado"
    assert parsed_broken.tags == ["ok"]

    # Large section splits around ~1000 chars with overlap and respects paragraph boundaries
    long_paras = [f"Parágrafo {i}: " + ("palavra " * 35) for i in range(8)]
    long_md = "## Seção Longa\n\n" + "\n\n".join(long_paras)
    long_chunks = chunk_markdown(long_md, max_chars=1000, overlap_chars=120)
    assert len(long_chunks) >= 2
    assert all(c.heading == "Seção Longa" for c in long_chunks)
    assert all(len(c.content) <= 1050 for c in long_chunks)
    # Second chunk should carry light overlap from tail of first chunk
    tail_words = long_chunks[0].content.split()[-5:]
    assert any(word in long_chunks[1].content for word in tail_words)


def test_incremental_sync_add_edit_reuse_and_delete(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"
    calls: list[list[str]] = []
    embedder = _make_topic_embedder(calls)

    note_a = _write(
        vault / "Projects" / "NotaA.md",
        "# Nota A\n\n## Parte 1\nConteúdo estável de arquitetura.\n\n## Parte 2\nTexto inicial sobre cache.\n",
    )
    note_b = _write(
        vault / "Domain" / "NotaB.md",
        "# Nota B\nConteúdo sobre finanças e orçamento anual.\n",
    )

    with ObsidianVaultRAG(vault, db_path=db_path, embed_fn=embedder) as rag:
        s1 = rag.sync_index(embed=True)
        assert s1.added_files == 2
        assert s1.embedded_chunks >= 3
        assert s1.pending_embeddings == 0
        initial_calls = len(calls)
        assert initial_calls == 1

        # Second sync with no modifications -> zero embed calls
        s2 = rag.sync_index(embed=True)
        assert s2.added_files == 0
        assert s2.updated_files == 0
        assert s2.deleted_files == 0
        assert s2.unchanged_files == 2
        assert s2.embedded_chunks == 0
        assert len(calls) == initial_calls

        # Edit ONLY Parte 2 of NotaA -> Parte 1 embedding should be reused, NotaB untouched
        _write(
            note_a,
            "# Nota A\n\n## Parte 1\nConteúdo estável de arquitetura.\n\n## Parte 2\nTexto atualizado sobre latência e Redis com detalhes extras.\n",
        )
        s3 = rag.sync_index(embed=True)
        assert s3.updated_files == 1
        assert s3.unchanged_files == 1
        assert s3.reused_embeddings >= 1
        assert s3.embedded_chunks == 1
        assert len(calls) == initial_calls + 1
        assert len(calls[-1]) == 1

        # Add a third note -> only new note gets embedded
        _write(vault / "Projects" / "NotaC.md", "# Nota C\nAta de reunião estratégica.\n")
        s4 = rag.sync_index(embed=True)
        assert s4.added_files == 1
        assert s4.unchanged_files == 2
        assert s4.embedded_chunks == 1

        # Delete NotaB -> removed from files, chunks, and FTS
        note_b.unlink()
        s5 = rag.sync_index(embed=True)
        assert s5.deleted_files == 1
        assert s5.total_notes == 2
        res_deleted = rag.search("orçamento", sync=False)
        assert all(hit.path != "Domain/NotaB.md" for hit in res_deleted.hits)


def test_lexical_search_portuguese_diacritics_and_query_sanitization(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"

    _write(
        vault / "Projects" / "SemAcento.md",
        "# Ata de reuniao\nDefinimos o plano de acao da equipe sem acentos.\n",
    )
    _write(
        vault / "Projects" / "ComAcento.md",
        "# Reunião Trimestral\nDecisões sobre métricas e priorização.\n",
    )

    with ObsidianVaultRAG(vault, db_path=db_path, api_key="") as rag:
        rag.sync_index(embed=False)

        # Query with accent finds note without accent (and with accent)
        res_accent = rag.search("reunião", limit=5, sync=False)
        assert res_accent.mode == "lexical"
        found_paths_1 = {h.path for h in res_accent.hits}
        assert "Projects/SemAcento.md" in found_paths_1
        assert "Projects/ComAcento.md" in found_paths_1

        # Query without accent finds note with accent (and without accent)
        res_plain = rag.search("reuniao", limit=5, sync=False)
        found_paths_2 = {h.path for h in res_plain.hits}
        assert "Projects/SemAcento.md" in found_paths_2
        assert "Projects/ComAcento.md" in found_paths_2

        # Special FTS5 syntax / operators in user input do not crash
        res_special = rag.search('reunião OR NOT "metricas" (foo:bar) ***', limit=5, sync=False)
        assert len(res_special.hits) >= 1


def test_hybrid_rrf_search_filters_and_note_diversity(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"
    embedder = _make_topic_embedder()

    # Semantically about felines ("gatos"/"mia"), no literal word "felinos"
    _write(
        vault / "Domain" / "Pets.md",
        "---\ntags: [animais, casa]\n---\n# Cuidados com Gatos\nMeu bichano mia toda manhã pedindo ração.\n",
    )
    # Hybrid match: has literal word "felinos" AND maps to feline axis
    _write(
        vault / "Projects" / "GuiaFelinos.md",
        "---\ntags: [animais/felinos, pesquisa]\n---\n# Estudo sobre Felinos\nComportamento de felinos domésticos e selvagens.\n",
    )
    # Unrelated note in another folder/tag
    _write(
        vault / "Ω" / "Financas.md",
        "---\ntags: [financas]\n---\n# Fluxo de Caixa\nRelatório de receita e despesa do trimestre.\n",
    )
    # Note with 4 sections all matching "arquitetura" to verify max 2 chunks per note
    _write(
        vault / "Projects" / "Monolito.md",
        (
            "# Arquitetura Monolito\n\n"
            "## Camada 1\nArquitetura de ingestão.\n\n"
            "## Camada 2\nArquitetura de filas.\n\n"
            "## Camada 3\nArquitetura de cache.\n\n"
            "## Camada 4\nArquitetura de observabilidade.\n"
        ),
    )

    with ObsidianVaultRAG(vault, db_path=db_path, embed_fn=embedder) as rag:
        result = rag.search("felinos", limit=6, sync=True)
        assert result.mode == "hybrid"
        assert result.warning is None
        assert len(result.hits) >= 2

        # GuiaFelinos matches BOTH lexical + semantic => ranked #1 with match_type="hybrid"
        assert result.hits[0].path == "Projects/GuiaFelinos.md"
        assert result.hits[0].match_type == "hybrid"

        # Pets has ZERO lexical overlap with "felinos" => matched via semantic vector!
        pets_hit = next((h for h in result.hits if h.path == "Domain/Pets.md"), None)
        assert pets_hit is not None
        assert pets_hit.match_type == "semantic"

        # Folder filter
        folder_res = rag.search("felinos", limit=6, folder="Domain", sync=False)
        assert [h.path for h in folder_res.hits] == ["Domain/Pets.md"]

        # Unicode folder filter
        omega_res = rag.search("despesa", limit=6, folder="Ω", sync=False)
        assert [h.path for h in omega_res.hits] == ["Ω/Financas.md"]

        # Tag filter (with leading # and nested prefix support)
        tag_res = rag.search("felinos", limit=6, tag="#animais", sync=False)
        assert {h.path for h in tag_res.hits} == {"Projects/GuiaFelinos.md", "Domain/Pets.md"}

        tag_specific = rag.search("felinos", limit=6, tag="pesquisa", sync=False)
        assert [h.path for h in tag_specific.hits] == ["Projects/GuiaFelinos.md"]

        # Diversity cap: at most 2 chunks per note
        div_res = rag.search("arquitetura", limit=6, sync=False)
        monolito_hits = [h for h in div_res.hits if h.path == "Projects/Monolito.md"]
        assert len(monolito_hits) == 2


def test_graceful_lexical_fallback_when_embeddings_fail(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"
    _write(vault / "Domain" / "Cache.md", "# Estratégia de Cache\nUso de Redis para baixa latência.\n")

    def failing_embedder(_texts: list[str]):
        raise RuntimeError("Simulated API outage")

    # Failure during sync + query falls back cleanly to lexical mode
    with ObsidianVaultRAG(vault, db_path=db_path, embed_fn=failing_embedder) as rag:
        result = rag.search("Redis", limit=5, sync=True)
        assert result.mode == "lexical"
        assert result.warning is not None
        assert len(result.hits) == 1
        assert result.hits[0].path == "Domain/Cache.md"
        assert result.hits[0].match_type == "lexical"

    # Failure ONLY during query embedding (index already has vectors) also falls back cleanly
    state = {"fail": False}
    good_embedder = _make_topic_embedder()

    def flaky_embedder(texts: list[str]):
        if state["fail"]:
            raise TimeoutError("Query embedding timed out")
        return good_embedder(texts)

    db_path_2 = tmp_path / "rag2.db"
    with ObsidianVaultRAG(vault, db_path=db_path_2, embed_fn=flaky_embedder) as rag:
        rag.sync_index(embed=True)
        state["fail"] = True
        res = rag.search("Redis", limit=5, sync=False)
        assert res.mode == "lexical"
        assert res.warning is not None
        assert len(res.hits) == 1
        assert res.hits[0].path == "Domain/Cache.md"


def test_read_note_full_section_fuzzy_truncation_and_traversal_protection(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"

    # Secret file outside vault to verify traversal is strictly blocked
    secret_outside = tmp_path / "secret.txt"
    secret_outside.write_text("TOP SECRET", encoding="utf-8")

    _write(
        vault / "Projects" / "Meu Projeto.md",
        """---
title: Roadmap do Produto
tags: [produto, planejamento]
aliases: [ProjX]
---
# Arquitetura
Resumo arquitetural geral.

## Cache
Detalhes do Redis e políticas de expiração.

### TTL
Tempo de vida padrão de 5 minutos.

## Observabilidade
Métricas Prometheus e logs estruturados.
""",
    )

    with ObsidianVaultRAG(vault, db_path=db_path, api_key="") as rag:
        rag.sync_index(embed=False)

        # Full note by exact path
        full = rag.read_note("Projects/Meu Projeto.md")
        assert full.path == "Projects/Meu Projeto.md"
        assert full.title == "Roadmap do Produto"
        assert full.tags == ["produto", "planejamento"]
        assert "Cache" in full.headings
        assert "Observabilidade" in full.headings
        assert full.truncated is False
        assert full.total_chars == len(full.content)
        assert "obsidian://open?" in full.obsidian_uri

        # Fuzzy lookup by stem (without folder or .md), by title, and by alias
        by_stem = rag.read_note("Meu Projeto")
        assert by_stem.path == "Projects/Meu Projeto.md"

        by_title = rag.read_note("Roadmap do Produto")
        assert by_title.path == "Projects/Meu Projeto.md"

        by_alias = rag.read_note("ProjX")
        assert by_alias.path == "Projects/Meu Projeto.md"

        # Section extraction by heading name (includes nested ### TTL, stops at ## Observabilidade)
        sec = rag.read_note("Meu Projeto", heading="Cache")
        assert "## Cache" in sec.content
        assert "### TTL" in sec.content
        assert "5 minutos" in sec.content
        assert "Observabilidade" not in sec.content

        # Section extraction by breadcrumb
        sec_bc = rag.read_note("Meu Projeto", heading="Arquitetura > Cache")
        assert "## Cache" in sec_bc.content
        assert "Observabilidade" not in sec_bc.content

        # Truncation
        short = rag.read_note("Projects/Meu Projeto.md", max_chars=80)
        assert short.truncated is True
        assert len(short.content) <= 80
        assert short.total_chars == full.total_chars

        # Strict path traversal protection
        with pytest.raises(ValueError):
            rag.read_note("../secret.txt")
        with pytest.raises(ValueError):
            rag.read_note("../../secret.txt")
        with pytest.raises(ValueError):
            rag.read_note("Projects/../../secret.txt")
        with pytest.raises(ValueError):
            rag.read_note(str(secret_outside))


def test_multithreaded_search_and_read(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"
    embedder = _make_topic_embedder()

    for i in range(6):
        _write(
            vault / "Domain" / f"Nota{i}.md",
            f"# Nota {i}\nConteúdo sobre arquitetura e cache número {i}.\n",
        )

    with ObsidianVaultRAG(vault, db_path=db_path, embed_fn=embedder) as rag:
        rag.sync_index(embed=True)

        def worker(idx: int) -> tuple[int, str]:
            res = rag.search("arquitetura", limit=4, sync=False)
            note = rag.read_note(f"Domain/Nota{idx}.md")
            return len(res.hits), note.title

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(6)))

        assert all(count >= 1 and title.startswith("Nota ") for count, title in results)


def test_max_embed_batches_and_default_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BRAIN_SCRAP_COMMUNITY_DIR", str(tmp_path / "appdata"))
    assert default_vault_rag_db_path() == tmp_path / "appdata" / "vault_rag.db"

    vault = tmp_path / "Vault"
    for i in range(70):
        _write(vault / "Batch" / f"N{i:03d}.md", f"# Nota {i}\nConteúdo sobre arquitetura {i}.\n")

    embedder = _make_topic_embedder()
    with ObsidianVaultRAG(vault, embed_fn=embedder) as rag:
        assert rag.db_path == tmp_path / "appdata" / "vault_rag.db"
        s1 = rag.sync_index(embed=True, max_embed_batches=1)
        assert s1.embedded_chunks == 64
        assert s1.pending_embeddings == 6

        s2 = rag.sync_index(embed=True, max_embed_batches=2)
        assert s2.embedded_chunks == 6
        assert s2.pending_embeddings == 0


def test_extract_note_dates_and_date_filters_with_recent_sort(tmp_path: Path):
    # Pure unit checks for extract_note_dates
    ts_ctime = datetime(2024, 2, 10, 9, 0, 0).timestamp()
    ts_mtime = datetime(2025, 8, 20, 15, 30, 0).timestamp()
    st = SimpleNamespace(st_ctime=ts_ctime, st_mtime=ts_mtime)

    assert extract_note_dates({"created": "2023-05-01", "date": "2024-01-01"}, st) == (
        "2023-05-01",
        "2025-08-20",
    )
    assert extract_note_dates({"date": date(2024, 4, 12)}, st) == ("2024-04-12", "2025-08-20")
    assert extract_note_dates({"data": "15/03/2024"}, st) == ("2024-03-15", "2025-08-20")
    assert extract_note_dates({"criado_em": "2024/07/09"}, st) == ("2024-07-09", "2025-08-20")
    assert extract_note_dates({"created_at": "2024-11-05T18:45:00-03:00"}, st) == (
        "2024-11-05",
        "2025-08-20",
    )
    # Invalid frontmatter date falls back to stat ctime/mtime
    assert extract_note_dates({"created": "99/99/2024"}, st) == ("2024-02-10", "2025-08-20")
    # If st_mtime < st_ctime (e.g. copied file), created_at fallback uses the earlier timestamp
    st_copied = SimpleNamespace(
        st_ctime=datetime(2026, 1, 10, 12, 0, 0).timestamp(),
        st_mtime=datetime(2024, 6, 1, 12, 0, 0).timestamp(),
    )
    assert extract_note_dates({}, st_copied) == ("2024-06-01", "2024-06-01")

    # End-to-end date filtering and sort_by="recent"
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"
    embedder = _make_topic_embedder()

    n1 = _write(
        vault / "Projects" / "Antiga.md",
        "---\ncreated: 2024-01-10\ntags: [arch]\n---\n# Arquitetura 2024\nArquitetura inicial com cache Redis.\n",
    )
    n2 = _write(
        vault / "Projects" / "Media.md",
        "---\ndate: 15/05/2025\ntags: [arch]\n---\n# Arquitetura 2025\nEvolução da arquitetura de cache.\n",
    )
    n3 = _write(
        vault / "Domain" / "Recente.md",
        "---\ncriado_em: 2026-01-05\ntags: [arch]\n---\n# Arquitetura 2026\nNova arquitetura distribuída com baixa latência.\n",
    )
    n4 = _write(
        vault / "Domain" / "Financas.md",
        "---\ncreated: 2025-11-01\ntags: [financas]\n---\n# Orçamento Anual\nControle de despesa e receita.\n",
    )

    os.utime(n1, (datetime(2024, 2, 1, 10, 0).timestamp(), datetime(2024, 2, 1, 10, 0).timestamp()))
    os.utime(n2, (datetime(2025, 6, 10, 10, 0).timestamp(), datetime(2025, 6, 10, 10, 0).timestamp()))
    os.utime(n3, (datetime(2026, 2, 15, 10, 0).timestamp(), datetime(2026, 2, 15, 10, 0).timestamp()))
    os.utime(n4, (datetime(2025, 12, 1, 10, 0).timestamp(), datetime(2025, 12, 1, 10, 0).timestamp()))

    with ObsidianVaultRAG(vault, db_path=db_path, embed_fn=embedder) as rag:
        rag.sync_index(embed=True)

        # Date range filter on modified_at
        mid_res = rag.search(
            "arquitetura",
            modified_after="2025-01-01",
            modified_before="2025-12-31",
            sync=False,
        )
        assert [h.path for h in mid_res.hits] == ["Projects/Media.md"]
        assert mid_res.hits[0].created_at == "2025-05-15"
        assert mid_res.hits[0].modified_at == "2025-06-10"

        # Date filter on created_at
        old_res = rag.search("arquitetura", created_before="2024-12-31", sync=False)
        assert [h.path for h in old_res.hits] == ["Projects/Antiga.md"]

        # sort_by="recent" orders relevant hits newest-modified first
        recent_q = rag.search("arquitetura", sort_by="recent", limit=6, sync=False)
        assert [h.path for h in recent_q.hits] == [
            "Domain/Recente.md",
            "Projects/Media.md",
            "Projects/Antiga.md",
        ]

        # Empty query with sort_by="recent" lists all recent notes ordered by modified_at DESC
        all_recent = rag.search("", sort_by="recent", limit=10, sync=False)
        assert all_recent.mode == "recent"
        assert [h.path for h in all_recent.hits] == [
            "Domain/Recente.md",
            "Domain/Financas.md",
            "Projects/Media.md",
            "Projects/Antiga.md",
        ]

        # Empty query with folder + modified_after filter
        filtered_recent = rag.search(
            "",
            folder="Projects",
            modified_after="2025-01-01",
            sort_by="recent",
            sync=False,
        )
        assert [h.path for h in filtered_recent.hits] == ["Projects/Media.md"]

        with pytest.raises(ValueError):
            rag.search("arquitetura", modified_after="not-a-date", sync=False)


def test_extract_note_links_wikilinks_markdown_frontmatter_and_exclusions():
    fm = {
        "up": "[[MOC Principal]]",
        "related": ["[[Projeto X]]", "[[Sub/Ref|Ref Alias]]", "![[capa.png]]"],
    }
    body = """
Texto com [[Nota Simples]], [[Pasta/Nota Alvo|Alias Personalizado]], [[Nota Sec#Seção 1|Ver Seção]]
e embed de nota ![[Resumo Embutido]].
Duplicado ignorado: [[nota simples]] e outra seção [[Nota Simples#Outra]].

Link markdown relativo [veja outra](./outra.md) e [com espaco](../Pasta/Minha%20Nota.md#Parte%202).
Links ignorados:
- Inline code `[[Ignorado Inline]]` e `[ignorado](./ignorado.md)`
- Externos [Google](https://google.com), [HTTP](http://example.com), [Mail](mailto:a@b.com), [Obs](obsidian://open?vault=V&file=N)
- Ancoras locais [[#Heading Local]] e [topo](#heading-local)
- Anexos ![[foto.png]], ![[diagrama.svg|400]], [[manual.pdf]], [planilha](dados.xlsx), [audio](som.mp3)

```markdown
[[Ignorado em Fenced Code]]
[Ignorado em Bloco](./bloco.md)
```
"""
    links = extract_note_links(body, frontmatter=fm)
    summary = [(l.target_raw, l.heading, l.alias, l.is_embed) for l in links]

    assert ("MOC Principal", "", "", False) in summary
    assert ("Projeto X", "", "", False) in summary
    assert ("Sub/Ref", "", "Ref Alias", False) in summary
    assert ("Nota Simples", "", "", False) in summary
    assert ("Nota Simples", "Outra", "", False) in summary
    assert ("Pasta/Nota Alvo", "", "Alias Personalizado", False) in summary
    assert ("Nota Sec", "Seção 1", "Ver Seção", False) in summary
    assert ("Resumo Embutido", "", "", True) in summary
    assert ("./outra.md", "", "veja outra", False) in summary
    assert ("../Pasta/Minha Nota.md", "Parte 2", "com espaco", False) in summary

    # Deduplication: [[Nota Simples]] and [[nota simples]] appear only once with empty heading
    assert sum(1 for l in links if l.target_raw.casefold() == "nota simples" and l.heading == "") == 1

    # Exclusions verified
    raw_targets = {l.target_raw for l in links}
    for forbidden in (
        "capa.png",
        "foto.png",
        "diagrama.svg",
        "manual.pdf",
        "dados.xlsx",
        "som.mp3",
        "Ignorado Inline",
        "./ignorado.md",
        "Ignorado em Fenced Code",
        "./bloco.md",
        "https://google.com",
        "http://example.com",
        "mailto:a@b.com",
    ):
        assert forbidden not in raw_targets


def test_note_links_resolution_backlinks_2hop_and_dangling_links(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "rag.db"

    secret_outside = tmp_path / "secret.txt"
    secret_outside.write_text("SECRET", encoding="utf-8")

    _write(
        vault / "MOC.md",
        """---
title: Mapa Central
related:
  - "[[Alpha]]"
---
# Mapa Central
Projeto principal em [[Projects/Alpha|Projeto Alpha]] e ideia futura [[Nota Inexistente]].
""",
    )
    _write(
        vault / "Projects" / "Alpha.md",
        """---
title: Projeto Alpha
---
# Projeto Alpha
Veja [Beta](./Beta.md), [[Gamma|Gama]], [[ApelidoDelta]] e a nota local [[Dup]].
""",
    )
    _write(
        vault / "Projects" / "Beta.md",
        """---
title: Módulo Beta
---
# Módulo Beta
Depende de [[Epsilon]] para arquitetura e cache.
""",
    )
    _write(
        vault / "Domain" / "Gamma.md",
        "# Gamma\nReferência técnica de domínio.\n",
    )
    _write(
        vault / "Domain" / "Delta.md",
        "---\ntitle: Nota Delta\naliases: [ApelidoDelta]\n---\n# Nota Delta\nConteúdo delta.\n",
    )
    _write(
        vault / "Domain" / "Epsilon.md",
        "# Epsilon\nServiço de segundo grau.\n",
    )
    # Duplicate stem across two folders: Alpha (in Projects/) should prefer Projects/Dup.md
    _write(vault / "Projects" / "Dup.md", "# Dup Local\nNa pasta Projects.\n")
    _write(vault / "Domain" / "Dup.md", "# Dup Distante\nNa pasta Domain.\n")

    with ObsidianVaultRAG(vault, db_path=db_path, api_key="") as rag:
        rag.sync_index(embed=False)

        # SearchHit exposes link counts and linked_notes
        res = rag.search("Projeto Alpha", sync=False)
        alpha_hit = next(h for h in res.hits if h.path == "Projects/Alpha.md")
        assert alpha_hit.links_out_count == 4
        assert alpha_hit.backlinks_count == 1
        assert "Projects/Beta" in alpha_hit.linked_notes
        assert "MOC" in alpha_hit.linked_notes
        assert len(alpha_hit.linked_notes) <= 5

        # read_note exposes dates, outgoing_links, and backlinks
        alpha_note = rag.read_note("Projects/Alpha.md")
        assert alpha_note.created_at != ""
        assert alpha_note.modified_at != ""
        out_paths = [l.path for l in alpha_note.outgoing_links]
        assert out_paths == [
            "Projects/Beta.md",
            "Domain/Gamma.md",
            "Domain/Delta.md",
            "Projects/Dup.md",  # Same-folder disambiguation preferred over Domain/Dup.md
        ]
        assert [b.path for b in alpha_note.backlinks] == ["MOC.md"]

        # get_note_links on MOC: includes dangling link + 2-hop neighbors
        moc_links = rag.get_note_links("MOC", direction="both", include_2hop=True, sync=False)
        assert moc_links.path == "MOC.md"
        assert moc_links.backlinks == []
        resolved_out = [l for l in moc_links.outgoing_links if l.path is not None]
        dangling_out = [l for l in moc_links.outgoing_links if l.path is None]
        assert any(l.path == "Projects/Alpha.md" for l in resolved_out)
        assert len(dangling_out) == 1
        assert dangling_out[0].target_raw == "Nota Inexistente"
        assert dangling_out[0].obsidian_uri == ""

        # 2-hop from MOC (via Alpha) includes Beta, Gamma, Delta, Projects/Dup — NOT MOC or Alpha
        hop2_paths = {l.path for l in moc_links.second_hop}
        assert "Projects/Beta.md" in hop2_paths
        assert "Domain/Gamma.md" in hop2_paths
        assert "Domain/Delta.md" in hop2_paths
        assert "MOC.md" not in hop2_paths
        assert "Projects/Alpha.md" not in hop2_paths

        # Direction filters work
        only_back = rag.get_note_links("Projects/Alpha.md", direction="backlinks", sync=False)
        assert only_back.outgoing_links == []
        assert [b.path for b in only_back.backlinks] == ["MOC.md"]

        only_out = rag.get_note_links("Projects/Alpha.md", direction="outgoing", sync=False)
        assert only_out.backlinks == []
        assert len(only_out.outgoing_links) == 4

        # 2-hop from Alpha reaches Epsilon (via Beta) without repeating Alpha or 1-hop neighbors
        alpha_2hop = rag.get_note_links("Projects/Alpha.md", include_2hop=True, sync=False)
        assert [l.path for l in alpha_2hop.second_hop] == ["Domain/Epsilon.md"]

        # Creating the previously dangling note resolves it on next sync
        new_note = _write(vault / "Domain" / "Nota Inexistente.md", "# Agora Existe\nCriada depois.\n")
        moc_after = rag.get_note_links("MOC.md", sync=True)
        resolved_after = {l.target_raw: l.path for l in moc_after.outgoing_links}
        assert resolved_after["Nota Inexistente"] == "Domain/Nota Inexistente.md"

        # Deleting it turns it back into an unresolved link
        new_note.unlink()
        moc_deleted = rag.get_note_links("MOC.md", sync=True)
        resolved_deleted = {l.target_raw: l.path for l in moc_deleted.outgoing_links}
        assert resolved_deleted["Nota Inexistente"] is None

        # Path traversal protection in get_note_links
        with pytest.raises(ValueError):
            rag.get_note_links("../secret.txt", sync=False)
        with pytest.raises(ValueError):
            rag.get_note_links(str(secret_outside), sync=False)


def test_v1_to_v2_migration_preserves_embeddings_with_zero_embed_calls(tmp_path: Path):
    vault = tmp_path / "Vault"
    db_path = tmp_path / "vault_rag.db"

    note_a = _write(
        vault / "Projects" / "NotaA.md",
        "---\ntitle: Nota A\ncreated: 2024-03-20\ntags: [arch]\n---\n# Nota A\nArquitetura ligada a [[NotaB]].\n",
    )
    note_b = _write(
        vault / "Domain" / "NotaB.md",
        "---\ntitle: Nota B\ndate: 10/04/2024\ntags: [financas]\n---\n# Nota B\nOrçamento e finanças do projeto.\n",
    )
    os.utime(note_a, (datetime(2025, 1, 15, 12, 0).timestamp(), datetime(2025, 1, 15, 12, 0).timestamp()))
    os.utime(note_b, (datetime(2025, 2, 20, 12, 0).timestamp(), datetime(2025, 2, 20, 12, 0).timestamp()))

    # Build a genuine v1 SQLite database (no created_at/modified_at columns, no note_links table)
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE files ("
            "path TEXT PRIMARY KEY, "
            "mtime_ns INTEGER NOT NULL, "
            "size INTEGER NOT NULL, "
            "sha256 TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "tags TEXT NOT NULL, "
            "aliases TEXT NOT NULL, "
            "headings TEXT NOT NULL, "
            "updated_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE chunks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "path TEXT NOT NULL, "
            "chunk_index INTEGER NOT NULL, "
            "heading TEXT NOT NULL, "
            "content TEXT NOT NULL, "
            "content_hash TEXT NOT NULL, "
            "embedding BLOB, "
            "embedding_model TEXT, "
            "embedding_dim INTEGER, "
            "FOREIGN KEY(path) REFERENCES files(path) ON DELETE CASCADE)"
        )
        conn.execute("CREATE INDEX idx_chunks_path ON chunks(path)")
        conn.execute("CREATE INDEX idx_chunks_content_hash ON chunks(content_hash)")
        conn.execute(
            "CREATE VIRTUAL TABLE chunks_fts USING fts5("
            "path, title, tags, aliases, heading, content, "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '1')")
        conn.execute("INSERT INTO meta(key, value) VALUES ('vault_path', ?)", (str(vault),))

        vec_a = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32).tobytes()
        vec_b = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32).tobytes()

        for rel_path, file_path, title, tags, heading, content, vec in (
            (
                "Projects/NotaA.md",
                note_a,
                "Nota A",
                ["arch"],
                "Nota A",
                "# Nota A\nArquitetura ligada a [[NotaB]].",
                vec_a,
            ),
            (
                "Domain/NotaB.md",
                note_b,
                "Nota B",
                ["financas"],
                "Nota B",
                "# Nota B\nOrçamento e finanças do projeto.",
                vec_b,
            ),
        ):
            st = file_path.stat()
            sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
            conn.execute(
                "INSERT INTO files(path, mtime_ns, size, sha256, title, tags, aliases, headings, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rel_path,
                    st.st_mtime_ns,
                    st.st_size,
                    sha,
                    title,
                    json.dumps(tags),
                    "[]",
                    json.dumps([title]),
                    1700000000.0,
                ),
            )
            cur = conn.execute(
                "INSERT INTO chunks(path, chunk_index, heading, content, content_hash, embedding, embedding_model, embedding_dim) "
                "VALUES (?, 0, ?, ?, ?, ?, ?, 4)",
                (rel_path, heading, content, f"hash-{title}", vec, DEFAULT_EMBEDDING_MODEL),
            )
            cid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO chunks_fts(rowid, path, title, tags, aliases, heading, content) "
                "VALUES (?, ?, ?, ?, '', ?, ?)",
                (cid, rel_path, title, " ".join(tags), heading, content),
            )

        before_chunks = conn.execute(
            "SELECT id, content_hash, embedding FROM chunks ORDER BY id"
        ).fetchall()
    conn.close()

    embed_calls: list[list[str]] = []
    spy_embedder = _make_topic_embedder(embed_calls)

    with ObsidianVaultRAG(vault, db_path=db_path, embed_fn=spy_embedder) as rag:
        stats = rag.sync_index(embed=True)
        assert stats.added_files == 0
        assert stats.updated_files == 0
        assert stats.deleted_files == 0
        assert stats.unchanged_files == 2
        assert stats.embedded_chunks == 0
        assert stats.pending_embeddings == 0
        assert len(embed_calls) == 0

        # 100% of original chunk rows and embedding blobs preserved intact
        after_chunks = [
            (row["id"], row["content_hash"], bytes(row["embedding"]))
            for row in rag._conn.execute("SELECT id, content_hash, embedding FROM chunks ORDER BY id").fetchall()
        ]
        assert after_chunks == before_chunks

        # Schema metadata version upgraded to 2
        meta_ver = rag._conn.execute(
            "SELECT value FROM meta WHERE key = 'metadata_schema_version'"
        ).fetchone()
        assert meta_ver is not None and str(meta_ver["value"]) == "2"

        # Dates were backfilled accurately
        dates_by_path = {
            row["path"]: (row["created_at"], row["modified_at"])
            for row in rag._conn.execute("SELECT path, created_at, modified_at FROM files").fetchall()
        }
        assert dates_by_path["Projects/NotaA.md"] == ("2024-03-20", "2025-01-15")
        assert dates_by_path["Domain/NotaB.md"] == ("2024-04-10", "2025-02-20")

        # Links were backfilled and resolved
        links_a = rag.get_note_links("Projects/NotaA.md", sync=False)
        assert [l.path for l in links_a.outgoing_links] == ["Domain/NotaB.md"]
        links_b = rag.get_note_links("Domain/NotaB.md", sync=False)
        assert [b.path for b in links_b.backlinks] == ["Projects/NotaA.md"]

        # Hybrid search uses the preserved embeddings immediately (only 1 embed call for the query)
        res = rag.search("arquitetura", sync=False)
        assert res.mode == "hybrid"
        assert len(embed_calls) == 1
        assert res.hits[0].path == "Projects/NotaA.md"
        assert res.hits[0].created_at == "2024-03-20"
        assert res.hits[0].modified_at == "2025-01-15"
        assert res.hits[0].links_out_count == 1
        assert "Domain/NotaB" in res.hits[0].linked_notes


