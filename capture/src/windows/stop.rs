//! The clean stop on Windows. There is no SIGTERM, and `Popen.terminate()` is TerminateProcess,
//! which leaves the WAV's sizes as the last periodic rewrite had them. So at startup the sidecar
//! creates a manual-reset named event, `Local\mnemosyne-stop-<its pid>`, and a thread waits on
//! it; the backend sets it (backend/mnemosyne/procs.py `request_stop`) and the recording ends as
//! on SIGTERM: final sizes, exit 0. Ctrl+C and Ctrl+Break (ctrlc) still work too.

use super::info::stop_event_name;
use windows::core::HSTRING;
use windows::Win32::Foundation::{HANDLE, WAIT_OBJECT_0};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject, INFINITE};

/// Create this process's stop event and call `on_stop` (once) from a thread when it is set.
/// Err when the event cannot be created; the recording then only ends by Ctrl+C or a kill.
pub fn listen(on_stop: impl FnOnce() + Send + 'static) -> anyhow::Result<()> {
    let name = HSTRING::from(stop_event_name(std::process::id()));
    // SAFETY: a NUL-terminated name; the handle is never closed (it lives as long as the
    // process, so the backend can always open it).
    let handle = unsafe { CreateEventW(None, true, false, &name) }
        .map_err(|e| anyhow::anyhow!("cannot create the stop event {name}: {e}"))?;
    // HANDLE is a raw pointer (not Send): carry it across as an integer.
    let raw = handle.0 as usize;
    std::thread::Builder::new()
        .name("stop-event".into())
        .spawn(move || {
            // SAFETY: the handle stays open for the life of the process.
            let r = unsafe { WaitForSingleObject(HANDLE(raw as *mut _), INFINITE) };
            if r == WAIT_OBJECT_0 {
                on_stop();
            }
        })
        .map_err(|e| anyhow::anyhow!("cannot start the stop-event thread: {e}"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::channel;
    use std::time::Duration;
    use windows::Win32::System::Threading::{OpenEventW, SetEvent, EVENT_MODIFY_STATE};

    #[test]
    fn setting_the_named_event_stops() {
        let (tx, rx) = channel();
        listen(move || tx.send(()).unwrap()).unwrap();
        // As the backend does it: open by name, set.
        let name = HSTRING::from(stop_event_name(std::process::id()));
        unsafe {
            let h = OpenEventW(EVENT_MODIFY_STATE, false, &name).unwrap();
            SetEvent(h).unwrap();
            let _ = windows::Win32::Foundation::CloseHandle(h);
        }
        rx.recv_timeout(Duration::from_secs(5)).unwrap();
    }
}
