//! The pure parts of the Windows side, tested on every OS: device ids, endpoint ids, the
//! Windows build that has process loopback, the microphone privacy switches, executable names.

/// The first Windows build with process loopback (`AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK`):
/// Windows Server 2022 / Windows 11. Windows 10 22H2 is 19045; there the system's audio is the
/// default output device's loopback (`loopback.rs`).
pub const PROCESS_LOOPBACK_BUILD: u32 = 20348;

/// Whether this build should have process loopback. Opening it is still what decides.
pub fn process_loopback_expected(build: Option<u32>) -> bool {
    build.is_some_and(|b| b >= PROCESS_LOOPBACK_BUILD)
}

/// Which way an endpoint carries audio, from its id: `{0.0.0.00000000}.{guid}` is an output
/// (render), `{0.0.1.00000000}.{guid}` an input (capture). None when the id is not one of these.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Flow {
    Render,
    Capture,
}

pub fn endpoint_flow(id: &str) -> Option<Flow> {
    let rest = id.strip_prefix('{')?;
    let (head, tail) = rest.split_once('}')?;
    let guid = tail.strip_prefix(".{")?.strip_suffix('}')?;
    let guid_ok = guid.len() == 36
        && guid.char_indices().all(|(i, c)| {
            if [8, 13, 18, 23].contains(&i) {
                c == '-'
            } else {
                c.is_ascii_hexdigit()
            }
        });
    if !guid_ok {
        return None;
    }
    let mut parts = head.split('.');
    let (a, b, flow) = (parts.next()?, parts.next()?, parts.next()?);
    let _state = parts.next()?;
    if parts.next().is_some() || a != "0" || b != "0" {
        return None;
    }
    match flow {
        "0" => Some(Flow::Render),
        "1" => Some(Flow::Capture),
        _ => None,
    }
}

/// The ids `devices` gives endpoints: the backend keys devices by an integer id (a PipeWire id,
/// a Core Audio AudioObjectID). Windows has none, so each endpoint id string is hashed (FNV-1a)
/// into one, stable across runs; 0 and 1 are skipped (1 is the `system` entry), a collision
/// takes the next free number.
pub fn device_ids(endpoint_ids: &[String]) -> Vec<u32> {
    let mut taken = std::collections::HashSet::from([0u32, 1u32]);
    endpoint_ids
        .iter()
        .map(|id| {
            let mut h: u32 = 0x811c_9dc5;
            for b in id.to_lowercase().bytes() {
                h ^= u32::from(b);
                h = h.wrapping_mul(0x0100_0193);
            }
            // Keep it positive as an i32 too, for any reader that is not careful.
            h &= 0x7fff_ffff;
            while !taken.insert(h) {
                h = (h + 1) & 0x7fff_ffff;
            }
            h
        })
        .collect()
}

/// The microphone privacy switches (Settings > Privacy > Microphone), as the registry has them:
/// `HKLM\...\CapabilityAccessManager\ConsentStore\microphone` `Value` (the device-wide switch),
/// the same key under HKCU (this user's "Microphone access") and its `NonPackaged` subkey ("Let
/// desktop apps access your microphone", which is what applies to us). Each "Allow", "Deny" or
/// missing. Returns the Mac's words: authorized, denied, or unknown when nothing could be read.
pub fn mic_authorization(
    machine: Option<&str>,
    user: Option<&str>,
    desktop_apps: Option<&str>,
) -> &'static str {
    let all = [machine, user, desktop_apps];
    if all.iter().flatten().any(|v| v.eq_ignore_ascii_case("Deny")) {
        return "denied";
    }
    if all
        .iter()
        .flatten()
        .any(|v| v.eq_ignore_ascii_case("Allow"))
    {
        return "authorized";
    }
    "unknown"
}

/// The file name of a Windows executable's path (`C:\Program Files\Zoom\bin\Zoom.exe` gives
/// `Zoom.exe`; a `\Device\HarddiskVolume3\...` path too).
pub fn exe_name(path: &str) -> String {
    path.trim_end_matches(['\\', '/'])
        .rsplit(['\\', '/'])
        .next()
        .unwrap_or("")
        .to_string()
}

/// `10.0.22631.4602` from the registry's version values.
pub fn version_text(
    major: Option<u32>,
    minor: Option<u32>,
    build: Option<u32>,
    ubr: Option<u32>,
) -> Option<String> {
    let build = build?;
    let mut s = format!("{}.{}.{build}", major.unwrap_or(10), minor.unwrap_or(0));
    if let Some(ubr) = ubr {
        s.push_str(&format!(".{ubr}"));
    }
    Some(s)
}

/// The stop event's name for a process, as backend/mnemosyne/procs.py `STOP_EVENT` has it.
pub fn stop_event_name(pid: u32) -> String {
    format!("Local\\mnemosyne-stop-{pid}")
}

#[cfg(test)]
mod tests {
    use super::*;

    const MIC: &str = "{0.0.1.00000000}.{8a3c1d2e-55f0-4b7e-9d1c-0123456789ab}";
    const SPEAKERS: &str = "{0.0.0.00000000}.{F1E2D3C4-B5A6-4978-8695-A4B3C2D1E0F9}";

    #[test]
    fn endpoint_ids_say_their_flow() {
        assert_eq!(endpoint_flow(MIC), Some(Flow::Capture));
        assert_eq!(endpoint_flow(SPEAKERS), Some(Flow::Render));
        for bad in [
            "system",
            "",
            "{0.0.1.00000000}",
            "{0.0.2.00000000}.{8a3c1d2e-55f0-4b7e-9d1c-0123456789ab}",
            "{0.0.1.00000000}.{8a3c1d2e-55f0-4b7e-9d1c-0123456789}",
            "{0.0.1.00000000}.{8a3c1d2e_55f0-4b7e-9d1c-0123456789ab}",
            "{1.0.1.00000000}.{8a3c1d2e-55f0-4b7e-9d1c-0123456789ab}",
            "{0.0.1}.{8a3c1d2e-55f0-4b7e-9d1c-0123456789ab}",
            "BuiltInMicrophoneDevice",
        ] {
            assert_eq!(endpoint_flow(bad), None, "{bad}");
        }
    }

    #[test]
    fn device_ids_are_stable_distinct_and_never_the_system_entry() {
        let ids = vec![MIC.to_string(), SPEAKERS.to_string()];
        let a = device_ids(&ids);
        assert_eq!(a, device_ids(&ids));
        assert_ne!(a[0], a[1]);
        assert!(a.iter().all(|i| *i > 1 && *i <= i32::MAX as u32));
        // The same endpoint keeps its id when others come and go.
        assert_eq!(device_ids(&[SPEAKERS.to_string()])[0], a[1]);
        // Case does not matter (Windows hands ids out in either case).
        assert_eq!(device_ids(&[MIC.to_uppercase()])[0], a[0]);
        // A repeated id (cannot happen, but) still gets its own number.
        let twice = device_ids(&[MIC.to_string(), MIC.to_string()]);
        assert_eq!(twice[1], twice[0] + 1);
    }

    #[test]
    fn the_privacy_switches_read_as_the_macs_words() {
        assert_eq!(
            mic_authorization(Some("Allow"), Some("Allow"), Some("Allow")),
            "authorized"
        );
        assert_eq!(
            mic_authorization(Some("Allow"), Some("Allow"), Some("Deny")),
            "denied"
        );
        assert_eq!(mic_authorization(Some("Deny"), None, None), "denied");
        assert_eq!(mic_authorization(None, Some("allow"), None), "authorized");
        assert_eq!(mic_authorization(None, None, None), "unknown");
        assert_eq!(mic_authorization(Some("Prompt"), None, None), "unknown");
    }

    #[test]
    fn executable_names() {
        assert_eq!(
            exe_name(r"C:\Users\Сергей\AppData\Roaming\Zoom\bin\Zoom.exe"),
            "Zoom.exe"
        );
        assert_eq!(
            exe_name(r"\Device\HarddiskVolume3\Windows\System32\svchost.exe"),
            "svchost.exe"
        );
        assert_eq!(exe_name("ms-teams.exe"), "ms-teams.exe");
        assert_eq!(exe_name(r"C:\x\"), "x");
        assert_eq!(exe_name(""), "");
    }

    #[test]
    fn versions_and_builds() {
        assert_eq!(
            version_text(Some(10), Some(0), Some(19045), Some(5371)).as_deref(),
            Some("10.0.19045.5371")
        );
        assert_eq!(
            version_text(None, None, Some(22631), None).as_deref(),
            Some("10.0.22631")
        );
        assert_eq!(version_text(Some(10), Some(0), None, Some(1)), None);
        assert!(!process_loopback_expected(Some(19045)));
        assert!(process_loopback_expected(Some(20348)));
        assert!(process_loopback_expected(Some(26100)));
        assert!(!process_loopback_expected(None));
    }

    #[test]
    fn the_stop_event_is_named_as_the_backend_names_it() {
        // backend/mnemosyne/procs.py: STOP_EVENT = "Local\\mnemosyne-stop-{pid}"
        assert_eq!(stop_event_name(4242), r"Local\mnemosyne-stop-4242");
    }
}
