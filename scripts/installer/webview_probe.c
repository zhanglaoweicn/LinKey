// Run as x64, like the desktop shell. The registry may contain stale versions.
#include <windows.h>
#include <wchar.h>
#ifndef _WIN64
#error LinKey requires an x64 compiler
#endif
typedef HRESULT (WINAPI *GetVersionFn)(PCWSTR, LPWSTR *);
int main(void) {
    wchar_t path[32768];
    DWORD n = GetModuleFileNameW(NULL, path, 32768);
    if (!n || n >= 32768 - 20) return 2;
    wchar_t *slash = wcsrchr(path, L'\\');
    if (!slash) return 2;
    wcscpy(slash + 1, L"WebView2Loader.dll");
    HMODULE lib = LoadLibraryExW(path, NULL, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR |
                                           LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!lib) return 2;
    GetVersionFn probe = (GetVersionFn)GetProcAddress(lib,
        "GetAvailableCoreWebView2BrowserVersionString");
    LPWSTR version = NULL;
    int ok = probe && SUCCEEDED(probe(NULL, &version)) && version && *version;
    CoTaskMemFree(version);
    FreeLibrary(lib);
    return ok ? 0 : 1;
}
