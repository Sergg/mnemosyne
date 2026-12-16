//! Child processes and platform names, for every OS the shell runs on.
//!
//! Linux and the Mac start the backend in a session of its own (setsid) and stop it with
//! SIGTERM, then SIGKILL of its process group. Windows has neither: the backend is started in a
//! new process group without a console window, asked to stop over HTTP
//! (`POST /api/system/shutdown`) and through its stop event (`Local\mnemosyne-stop-<pid>`, the
//! backend's procs.py), and its process tree is terminated if it is still there after the grace
//! period. The backend is never put in a kill-on-close Job Object: it must outlive an app that
//! crashes while it records (CLAUDE.md "Backend lifetime"). `uv sync` runs are (`assign_to_uv_job`):
//! they end with the app.

use std::path::{Path, PathBuf};
use std::process::{Child, Command};

/// `name` with the platform's executable suffix (`mnemosyne-uv` -> `mnemosyne-uv.exe` on Windows).
pub fn exe_name(name: &str) -> String {
    exe_name_for(name, cfg!(windows))
}

fn exe_name_for(name: &str, windows: bool) -> String {
    if windows && !name.to_ascii_lowercase().ends_with(".exe") {
        format!("{name}.exe")
    } else {
        name.to_string()
    }
}

/// The venv's Python: `bin/python` on Linux and the Mac, `Scripts\python.exe` on Windows.
pub fn venv_python(venv: &Path) -> PathBuf {
    venv_python_for(venv, cfg!(windows))
}

fn venv_python_for(venv: &Path, windows: bool) -> PathBuf {
    if windows {
        venv.join("Scripts").join("python.exe")
    } else {
        venv.join("bin").join("python")
    }
}

/// Where the per-user venv and uv's managed Python live. Windows: a short root,
/// `%LOCALAPPDATA%\Mn`, because torch's and NVIDIA's wheels hold paths close to MAX_PATH (260).
/// Elsewhere: the app's local data dir, as before.
pub fn install_root(app_local_data: &Path, local_data: Option<&Path>) -> PathBuf {
    match local_data {
        Some(local) if cfg!(windows) => local.join("Mn"),
        _ => app_local_data.to_path_buf(),
    }
}

/// Whether `binary` is a file in a directory on PATH. On Windows a name without an extension
/// also matches with each of PATHEXT's (`nvidia-smi` finds `nvidia-smi.exe`).
pub fn on_path(binary: &str) -> bool {
    let Some(paths) = std::env::var_os("PATH") else {
        return false;
    };
    let names = candidate_names(
        binary,
        cfg!(windows),
        std::env::var("PATHEXT").ok().as_deref(),
    );
    std::env::split_paths(&paths).any(|dir| names.iter().any(|n| dir.join(n).is_file()))
}

fn candidate_names(binary: &str, windows: bool, pathext: Option<&str>) -> Vec<String> {
    let mut names = vec![binary.to_string()];
    if windows && Path::new(binary).extension().is_none() {
        let exts = pathext
            .filter(|p| !p.trim().is_empty())
            .unwrap_or(".COM;.EXE;.BAT;.CMD");
        for ext in exts.split(';').map(str::trim).filter(|e| !e.is_empty()) {
            names.push(format!("{binary}{}", ext.to_ascii_lowercase()));
        }
    }
    names
}

// ---- spawning -----------------------------------------------------------------------------

#[cfg(windows)]
mod flags {
    pub const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
    pub const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x0100_0000;
    pub const CREATE_NO_WINDOW: u32 = 0x0800_0000;
}

/// No console window flashing up for a child (uv, Python, a sidecar) on Windows; nothing elsewhere.
pub fn no_window(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(flags::CREATE_NO_WINDOW);
    }
    #[cfg(not(windows))]
    let _ = cmd;
}

/// Start the backend so it can outlive the app (and the app can stop all of it): its own
/// session on Linux and the Mac; on Windows a new process group without a console, out of any
/// job the app was started in (a terminal's or an IDE's job would kill it with the app) when
/// that job allows it.
pub fn spawn_detached(cmd: &mut Command) -> std::io::Result<Child> {
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // SAFETY: setsid is async-signal-safe; nothing else runs between fork and exec.
        unsafe {
            cmd.pre_exec(|| {
                libc::setsid();
                Ok(())
            });
        }
        cmd.spawn()
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let base = flags::CREATE_NEW_PROCESS_GROUP | flags::CREATE_NO_WINDOW;
        cmd.creation_flags(base | flags::CREATE_BREAKAWAY_FROM_JOB);
        match cmd.spawn() {
            Ok(child) => Ok(child),
            // In a job that does not allow breaking away: stay in it.
            Err(e) if e.raw_os_error() == Some(5) => {
                log::warn!("Backend started inside the app's job (no breakaway allowed)");
                cmd.creation_flags(base);
                cmd.spawn()
            }
            Err(e) => Err(e),
        }
    }
    #[cfg(not(any(unix, windows)))]
    cmd.spawn()
}

/// Windows: put a `uv sync` run into a job that is killed when the app ends (its handle is
/// closed only when the app's process goes away), so a quit or crash does not leave uv
/// installing into the venv. Nothing elsewhere.
pub fn assign_to_uv_job(child: &Child) {
    #[cfg(windows)]
    win::assign_to_kill_on_close_job(child);
    #[cfg(not(windows))]
    let _ = child;
}

// ---- stopping -----------------------------------------------------------------------------

/// Ask a process to stop cleanly: SIGTERM, or on Windows its stop event (only processes that
/// listen for it, like the backend, have one). Returns whether it could be asked.
pub fn request_stop(pid: u32) -> bool {
    #[cfg(unix)]
    {
        // SAFETY: plain kill(2).
        unsafe { libc::kill(pid as i32, libc::SIGTERM) == 0 }
    }
    #[cfg(windows)]
    {
        win::set_stop_event(pid)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = pid;
        false
    }
}

/// Kill one process now (SIGKILL; TerminateProcess on Windows). What it started is left, as
/// a recorder in a session of its own is on Linux (recovery takes it over).
pub fn kill_now(pid: u32) {
    #[cfg(unix)]
    // SAFETY: plain kill(2).
    unsafe {
        libc::kill(pid as i32, libc::SIGKILL);
    }
    #[cfg(windows)]
    win::kill(pid);
    #[cfg(not(any(unix, windows)))]
    let _ = pid;
}

/// Windows: TerminateProcess of a process and everything descended from it (a group kill).
#[cfg(windows)]
pub fn kill_tree(pid: u32) {
    win::kill_tree(pid);
}

/// Unix: signal the child's whole process group (it was started with setsid).
#[cfg(unix)]
pub fn signal_group(child: &Child, signal: i32) {
    // SAFETY: plain kill(2) on the group the child leads.
    unsafe {
        libc::kill(-(child.id() as i32), signal);
    }
}

/// Windows: the session is logging off or shutting down (GetSystemMetrics(SM_SHUTTINGDOWN)).
/// tao turns WM_ENDSESSION into the app's exit, so RunEvent::Exit asks this. False elsewhere.
pub fn session_ending() -> bool {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_SHUTTINGDOWN};
        // SAFETY: a plain query.
        unsafe { GetSystemMetrics(SM_SHUTTINGDOWN) != 0 }
    }
    #[cfg(not(windows))]
    false
}

/// Whether a shared library can be loaded (and is unloaded right away): `libcuda.so.1` with
/// dlopen; on Windows a DLL from System32 only (`nvcuda.dll`, `vulkan-1.dll`), never from the
/// app's or the current directory.
pub fn lib_loadable(name: &str) -> bool {
    #[cfg(unix)]
    {
        let Ok(c) = std::ffi::CString::new(name) else {
            return false;
        };
        // SAFETY: dlopen with a valid C string; the handle is closed right away.
        unsafe {
            let h = libc::dlopen(c.as_ptr(), libc::RTLD_LAZY);
            if h.is_null() {
                false
            } else {
                libc::dlclose(h);
                true
            }
        }
    }
    #[cfg(windows)]
    {
        win::system_dll_loadable(name)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = name;
        false
    }
}

#[cfg(windows)]
mod win {
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;
    use std::sync::OnceLock;

    use windows_sys::Win32::Foundation::{CloseHandle, FreeLibrary, HANDLE, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
        TH32CS_SNAPPROCESS,
    };
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    use windows_sys::Win32::System::LibraryLoader::{LoadLibraryExW, LOAD_LIBRARY_SEARCH_SYSTEM32};
    use windows_sys::Win32::System::Threading::{
        OpenEventW, OpenProcess, SetEvent, TerminateProcess, EVENT_MODIFY_STATE, PROCESS_TERMINATE,
    };

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    /// The backend's stop event (backend/mnemosyne/procs.py `STOP_EVENT`).
    pub fn set_stop_event(pid: u32) -> bool {
        let name = wide(&format!("Local\\mnemosyne-stop-{pid}"));
        // SAFETY: a valid NUL-terminated name; the handle is closed below.
        unsafe {
            let h = OpenEventW(EVENT_MODIFY_STATE, 0, name.as_ptr());
            if h.is_null() {
                return false;
            }
            let ok = SetEvent(h) != 0;
            CloseHandle(h);
            ok
        }
    }

    /// `pid` and every process descended from it, parents first.
    fn tree(pid: u32) -> Vec<u32> {
        let mut parents: Vec<(u32, u32)> = Vec::new();
        // SAFETY: the snapshot handle is checked and closed; the entry's dwSize is set.
        unsafe {
            let snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
            if snap == INVALID_HANDLE_VALUE {
                return vec![pid];
            }
            let mut entry: PROCESSENTRY32W = std::mem::zeroed();
            entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
            if Process32FirstW(snap, &mut entry) != 0 {
                loop {
                    parents.push((entry.th32ProcessID, entry.th32ParentProcessID));
                    if Process32NextW(snap, &mut entry) == 0 {
                        break;
                    }
                }
            }
            CloseHandle(snap);
        }
        let mut out = vec![pid];
        let mut i = 0;
        while i < out.len() {
            let parent = out[i];
            for &(child, ppid) in &parents {
                // Pids are reused: a parent pid may name a process that exited long ago, and
                // pid 0 is the idle process.
                if ppid == parent && child != 0 && child != parent && !out.contains(&child) {
                    out.push(child);
                }
            }
            i += 1;
        }
        out
    }

    pub fn kill(pid: u32) {
        // SAFETY: the handle is checked and closed.
        unsafe {
            let h = OpenProcess(PROCESS_TERMINATE, 0, pid);
            if !h.is_null() {
                TerminateProcess(h, 1);
                CloseHandle(h);
            }
        }
    }

    pub fn kill_tree(pid: u32) {
        for p in tree(pid) {
            kill(p);
        }
    }

    /// One job for every uv run, killed when its handle closes: at the app's exit.
    fn uv_job() -> Option<HANDLE> {
        struct Job(HANDLE);
        // SAFETY: a kernel handle, usable from any thread; never closed while the app runs.
        unsafe impl Send for Job {}
        unsafe impl Sync for Job {}
        static JOB: OnceLock<Option<Job>> = OnceLock::new();
        JOB.get_or_init(|| {
            // SAFETY: the job is created and configured once; on failure the handle is closed.
            unsafe {
                let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
                if job.is_null() {
                    return None;
                }
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                let ok = SetInformationJobObject(
                    job,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const core::ffi::c_void,
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                );
                if ok == 0 {
                    CloseHandle(job);
                    return None;
                }
                Some(Job(job))
            }
        })
        .as_ref()
        .map(|j| j.0)
    }

    pub fn assign_to_kill_on_close_job(child: &Child) {
        let Some(job) = uv_job() else {
            log::warn!("No job object for uv; it may outlive the app");
            return;
        };
        // SAFETY: both handles are valid for the duration of the call.
        let ok = unsafe { AssignProcessToJobObject(job, child.as_raw_handle() as HANDLE) };
        if ok == 0 {
            log::warn!(
                "Could not put uv in the app's job: {}",
                std::io::Error::last_os_error()
            );
        }
    }

    pub fn system_dll_loadable(name: &str) -> bool {
        let w = wide(name);
        // SAFETY: a valid NUL-terminated name; the module is freed right away.
        unsafe {
            let h = LoadLibraryExW(
                w.as_ptr(),
                std::ptr::null_mut(),
                LOAD_LIBRARY_SEARCH_SYSTEM32,
            );
            if h.is_null() {
                false
            } else {
                FreeLibrary(h);
                true
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exe_names() {
        assert_eq!(exe_name_for("mnemosyne-uv", true), "mnemosyne-uv.exe");
        assert_eq!(exe_name_for("ffmpeg.exe", true), "ffmpeg.exe");
        assert_eq!(exe_name_for("FFMPEG.EXE", true), "FFMPEG.EXE");
        assert_eq!(exe_name_for("mnemosyne-uv", false), "mnemosyne-uv");
    }

    #[test]
    fn venv_pythons() {
        let venv = Path::new("venv");
        assert_eq!(
            venv_python_for(venv, true),
            venv.join("Scripts").join("python.exe")
        );
        assert_eq!(
            venv_python_for(venv, false),
            venv.join("bin").join("python")
        );
    }

    #[test]
    fn pathext_candidates() {
        assert_eq!(
            candidate_names("nvidia-smi", false, Some(".EXE")),
            vec!["nvidia-smi"]
        );
        assert_eq!(
            candidate_names("nvidia-smi", true, Some(".COM;.EXE; ;")),
            vec!["nvidia-smi", "nvidia-smi.com", "nvidia-smi.exe"]
        );
        assert_eq!(candidate_names("x.exe", true, Some(".EXE")), vec!["x.exe"]);
        assert_eq!(candidate_names("x", true, None).len(), 5);
    }

    #[test]
    fn install_root_is_short_on_windows_only() {
        let app = Path::new("/data/com.corpetty.mnemosyne");
        let local = Path::new("/local");
        let root = install_root(app, Some(local));
        if cfg!(windows) {
            assert_eq!(root, local.join("Mn"));
        } else {
            assert_eq!(root, app);
        }
        assert_eq!(install_root(app, None), app);
    }
}
