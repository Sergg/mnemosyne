//! The processes using a microphone right now, for `apps` (auto-record): the audio sessions on
//! every active capture endpoint (`IAudioSessionManager2`, what the volume mixer reads), an
//! active session meaning a running input stream. Reading them needs no permission. Each
//! session's process id gives the executable's file name (`Zoom.exe`, `ms-teams.exe`,
//! `chrome.exe`), which goes in `bundle_id` (the backend's streams.py tells a Windows entry by
//! its ".exe") and in `name`.

use super::com::{self, Com};
use super::info::exe_name;
use crate::apps::RawProcess;
use anyhow::Result;
use windows::core::{Interface, PWSTR};
use windows::Win32::Foundation::{CloseHandle, S_OK};
use windows::Win32::Media::Audio::{
    eCapture, AudioSessionStateActive, IAudioSessionControl2, IAudioSessionManager2,
    DEVICE_STATE_ACTIVE,
};
use windows::Win32::System::Com::CLSCTX_ALL;
use windows::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};

/// Every session on every active capture endpoint. A session that cannot be read is left out.
pub fn all() -> Result<Vec<RawProcess>> {
    let _com = Com::init()?;
    let enumerator = com::enumerator()?;
    let mut out = Vec::new();
    // SAFETY: COM calls on live objects; indexes are below the counts.
    unsafe {
        let devices = enumerator.EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE)?;
        for i in 0..devices.GetCount()? {
            let Ok(device) = devices.Item(i) else {
                continue;
            };
            let Ok(manager) = device.Activate::<IAudioSessionManager2>(CLSCTX_ALL, None) else {
                continue;
            };
            let Ok(sessions) = manager.GetSessionEnumerator() else {
                continue;
            };
            for j in 0..sessions.GetCount().unwrap_or(0) {
                let Ok(session) = sessions.GetSession(j) else {
                    continue;
                };
                let Ok(control) = session.cast::<IAudioSessionControl2>() else {
                    continue;
                };
                if control.IsSystemSoundsSession() == S_OK {
                    continue;
                }
                // AUDCLNT_S_NO_SINGLE_PROCESS still gives the first process's id.
                let Ok(pid) = control.GetProcessId() else {
                    continue;
                };
                let running_input = session
                    .GetState()
                    .map(|s| s == AudioSessionStateActive)
                    .unwrap_or(false);
                let name = if running_input {
                    executable_name(pid)
                } else {
                    String::new()
                };
                out.push(RawProcess {
                    pid: pid as i32,
                    bundle_id: name.clone(),
                    name,
                    running_input,
                });
            }
        }
    }
    Ok(out)
}

/// The executable's file name, "" when the process cannot be opened (gone, or protected).
fn executable_name(pid: u32) -> String {
    if pid == 0 {
        return String::new();
    }
    // SAFETY: the handle is closed; the buffer holds `len` UTF-16 units.
    unsafe {
        let Ok(process) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) else {
            return String::new();
        };
        let mut buf = vec![0u16; 1024];
        let mut len = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(
            process,
            PROCESS_NAME_WIN32,
            PWSTR(buf.as_mut_ptr()),
            &mut len,
        );
        let _ = CloseHandle(process);
        if ok.is_err() {
            return String::new();
        }
        let len = (len as usize).min(buf.len());
        exe_name(&String::from_utf16_lossy(&buf[..len]))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_session_list_can_be_read_and_this_process_has_a_name() {
        // A hosted runner may have no capture endpoint; the call itself must work.
        all().unwrap();
        let own = std::process::id() as i32;
        assert!(crate::apps::list().unwrap().iter().all(|p| p.pid != own));
        let name = executable_name(std::process::id());
        assert!(name.to_ascii_lowercase().ends_with(".exe"), "{name}");
    }
}
