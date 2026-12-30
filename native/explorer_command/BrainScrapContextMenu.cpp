#include <windows.h>
#include <shobjidl.h>
#include <shlwapi.h>
#include <strsafe.h>
#include <new>

namespace {
const CLSID CLSID_BrainScrapContextMenu = {0x420ea57e, 0xfde2, 0x4325, {0xa1, 0x26, 0x57, 0xa4, 0x2c, 0x79, 0xd3, 0x10}};
HINSTANCE g_module = nullptr;
volatile LONG g_objects = 0;
volatile LONG g_locks = 0;

bool append_path(wchar_t* path, size_t capacity, const wchar_t* suffix) {
    return SUCCEEDED(StringCchCatW(path, capacity, suffix));
}

bool project_root(wchar_t* output, size_t capacity) {
    DWORD length = GetModuleFileNameW(g_module, output, static_cast<DWORD>(capacity));
    if (length == 0 || length >= capacity) return false;
    if (!PathRemoveFileSpecW(output) || !PathRemoveFileSpecW(output) ||
        !PathRemoveFileSpecW(output)) return false;
    return true;
}

HRESULT launch_capture(const wchar_t* file) {
    wchar_t root[MAX_PATH]{};
    if (!project_root(root, _countof(root))) return HRESULT_FROM_WIN32(GetLastError());

    wchar_t executable[MAX_PATH]{};
    if (FAILED(StringCchCopyW(executable, _countof(executable), root)) ||
        !append_path(executable, _countof(executable), L"\\.venv\\Scripts\\pythonw.exe")) {
        return HRESULT_FROM_WIN32(ERROR_INSUFFICIENT_BUFFER);
    }
    if (GetFileAttributesW(executable) == INVALID_FILE_ATTRIBUTES) return HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND);

    wchar_t command[32768]{};
    HRESULT hr = StringCchPrintfW(command, _countof(command), L"\"%s\" -m brain_scrap send-file \"%s\"", executable, file);
    if (FAILED(hr)) return hr;

    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION process{};
    if (!CreateProcessW(executable, command, nullptr, nullptr, FALSE, CREATE_NO_WINDOW | DETACHED_PROCESS,
                        nullptr, root, &startup, &process)) {
        return HRESULT_FROM_WIN32(GetLastError());
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return S_OK;
}

class BrainScrapCommand final : public IExplorerCommand {
public:
    BrainScrapCommand() { InterlockedIncrement(&g_objects); }
    ~BrainScrapCommand() { InterlockedDecrement(&g_objects); }

    IFACEMETHODIMP QueryInterface(REFIID iid, void** object) override {
        if (!object) return E_POINTER;
        *object = nullptr;
        if (IsEqualIID(iid, IID_IUnknown) || IsEqualIID(iid, IID_IExplorerCommand)) {
            *object = static_cast<IExplorerCommand*>(this);
            AddRef();
            return S_OK;
        }
        return E_NOINTERFACE;
    }
    IFACEMETHODIMP_(ULONG) AddRef() override { return static_cast<ULONG>(InterlockedIncrement(&references_)); }
    IFACEMETHODIMP_(ULONG) Release() override {
        ULONG count = static_cast<ULONG>(InterlockedDecrement(&references_));
        if (!count) delete this;
        return count;
    }
    IFACEMETHODIMP GetTitle(IShellItemArray*, LPWSTR* title) override {
        if (!title) return E_POINTER;
        *title = static_cast<LPWSTR>(CoTaskMemAlloc(sizeof(L"Enviar para Segundo Cérebro")));
        if (!*title) return E_OUTOFMEMORY;
        return StringCchCopyW(*title, _countof(L"Enviar para Segundo Cérebro"), L"Enviar para Segundo Cérebro");
    }
    IFACEMETHODIMP GetIcon(IShellItemArray*, LPWSTR* icon) override {
        if (!icon) return E_POINTER;
        *icon = nullptr;
        wchar_t appdata[MAX_PATH]{};
        DWORD length = GetEnvironmentVariableW(L"APPDATA", appdata, _countof(appdata));
        if (!length || length >= _countof(appdata)) return HRESULT_FROM_WIN32(GetLastError());
        if (!append_path(appdata, _countof(appdata), L"\\Brain-Scrap Community\\assets\\brain_scrap.ico")) return HRESULT_FROM_WIN32(ERROR_INSUFFICIENT_BUFFER);
        size_t chars = wcslen(appdata) + 1;
        *icon = static_cast<LPWSTR>(CoTaskMemAlloc(chars * sizeof(wchar_t)));
        if (!*icon) return E_OUTOFMEMORY;
        HRESULT hr = StringCchCopyW(*icon, chars, appdata);
        if (FAILED(hr)) { CoTaskMemFree(*icon); *icon = nullptr; }
        return hr;
    }
    IFACEMETHODIMP GetToolTip(IShellItemArray*, LPWSTR* tip) override {
        if (!tip) return E_POINTER;
        *tip = nullptr;
        return E_NOTIMPL;
    }
    IFACEMETHODIMP GetCanonicalName(GUID* name) override {
        if (!name) return E_POINTER;
        *name = CLSID_BrainScrapContextMenu;
        return S_OK;
    }
    IFACEMETHODIMP GetState(IShellItemArray*, BOOL, EXPCMDSTATE* state) override {
        if (!state) return E_POINTER;
        *state = ECS_ENABLED;
        return S_OK;
    }
    IFACEMETHODIMP Invoke(IShellItemArray* items, IBindCtx*) override {
        if (!items) return E_INVALIDARG;
        DWORD count = 0;
        HRESULT hr = items->GetCount(&count);
        if (FAILED(hr)) return hr;
        HRESULT firstFailure = S_OK;
        for (DWORD index = 0; index < count; ++index) {
            IShellItem* item = nullptr;
            hr = items->GetItemAt(index, &item);
            if (FAILED(hr)) { if (SUCCEEDED(firstFailure)) firstFailure = hr; continue; }
            PWSTR path = nullptr;
            hr = item->GetDisplayName(SIGDN_FILESYSPATH, &path);
            item->Release();
            if (SUCCEEDED(hr) && path) {
                hr = launch_capture(path);
                CoTaskMemFree(path);
            }
            if (FAILED(hr) && SUCCEEDED(firstFailure)) firstFailure = hr;
        }
        return firstFailure;
    }
    IFACEMETHODIMP GetFlags(EXPCMDFLAGS* flags) override {
        if (!flags) return E_POINTER;
        *flags = ECF_DEFAULT;
        return S_OK;
    }
    IFACEMETHODIMP EnumSubCommands(IEnumExplorerCommand** commands) override {
        if (!commands) return E_POINTER;
        *commands = nullptr;
        return E_NOTIMPL;
    }
private:
    volatile LONG references_ = 1;
};

class BrainScrapClassFactory final : public IClassFactory {
public:
    BrainScrapClassFactory() { InterlockedIncrement(&g_objects); }
    ~BrainScrapClassFactory() { InterlockedDecrement(&g_objects); }
    IFACEMETHODIMP QueryInterface(REFIID iid, void** object) override {
        if (!object) return E_POINTER;
        *object = nullptr;
        if (IsEqualIID(iid, IID_IUnknown) || IsEqualIID(iid, IID_IClassFactory)) {
            *object = static_cast<IClassFactory*>(this); AddRef(); return S_OK;
        }
        return E_NOINTERFACE;
    }
    IFACEMETHODIMP_(ULONG) AddRef() override { return static_cast<ULONG>(InterlockedIncrement(&references_)); }
    IFACEMETHODIMP_(ULONG) Release() override {
        ULONG count = static_cast<ULONG>(InterlockedDecrement(&references_));
        if (!count) delete this;
        return count;
    }
    IFACEMETHODIMP CreateInstance(IUnknown* outer, REFIID iid, void** object) override {
        if (!object) return E_POINTER;
        *object = nullptr;
        if (outer) return CLASS_E_NOAGGREGATION;
        auto* command = new (std::nothrow) BrainScrapCommand();
        if (!command) return E_OUTOFMEMORY;
        HRESULT hr = command->QueryInterface(iid, object);
        command->Release();
        return hr;
    }
    IFACEMETHODIMP LockServer(BOOL lock) override {
        if (lock) InterlockedIncrement(&g_locks); else InterlockedDecrement(&g_locks);
        return S_OK;
    }
private:
    volatile LONG references_ = 1;
};
}

STDAPI DllGetClassObject(REFCLSID clsid, REFIID iid, void** object) {
    if (!IsEqualCLSID(clsid, CLSID_BrainScrapContextMenu)) return CLASS_E_CLASSNOTAVAILABLE;
    auto* factory = new (std::nothrow) BrainScrapClassFactory();
    if (!factory) return E_OUTOFMEMORY;
    HRESULT hr = factory->QueryInterface(iid, object);
    factory->Release();
    return hr;
}

STDAPI DllCanUnloadNow() {
    return (InterlockedCompareExchange(&g_objects, 0, 0) == 0 && InterlockedCompareExchange(&g_locks, 0, 0) == 0) ? S_OK : S_FALSE;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) { g_module = instance; DisableThreadLibraryCalls(instance); }
    return TRUE;
}
