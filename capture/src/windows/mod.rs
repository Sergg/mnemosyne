//! Windows: WASAPI endpoints, the microphone through a shared-mode capture stream, the
//! system's audio through process loopback (Windows 11) or the default output's loopback
//! (Windows 10), the microphone through the Voice Capture DSP with `--voice-processing` (echo
//! cancellation, voice.rs), audio sessions for `apps`, the named stop event. Windows 10 22H2
//! and 11, x64.
//! Design: docs/plans/2026-12-16-windows.md §5.2.
//!
//! `aec`, `format`, `timeline` and `info` are pure and build (and are tested) on every OS; the rest
//! is Windows only. The `windows` crate is named `::windows` here: this module shares its name.

pub mod aec;
pub mod format;
pub mod info;
pub mod timeline;

#[cfg(windows)]
pub mod com;
#[cfg(windows)]
pub mod loopback;
#[cfg(windows)]
pub mod mic;
#[cfg(windows)]
pub mod processes;
#[cfg(windows)]
pub mod stop;
#[cfg(windows)]
pub mod voice;
#[cfg(windows)]
pub mod wasapi;

#[cfg(windows)]
pub use platform::*;

#[cfg(windows)]
mod platform {
    use super::com::{self, Com};
    use super::info::{self, device_ids};
    use super::{loopback, mic, voice, wasapi};
    use crate::devices::Device;
    use crate::source::Source;
    use ::windows::Win32::System::Registry::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE};
    use anyhow::Result;
    use serde_json::{json, Map, Value};

    pub const SYSTEM_TARGET: &str = crate::SYSTEM_TARGET;

    /// The entry `devices` adds for the system's audio, as on the Mac (id 1, never a hashed
    /// endpoint id: `info::device_ids` skips it).
    pub fn system_entry() -> Device {
        Device {
            id: 1,
            name: SYSTEM_TARGET.to_string(),
            description: loopback::NAME.to_string(),
            media_class: "Audio/Sink".to_string(),
            is_monitor: false,
            is_echo_cancelled: false,
            default: false,
        }
    }

    /// The active endpoints in the backend's shape: `system` first, then every input as an
    /// `Audio/Source` (`default` marks the default input), then every output as an
    /// `Audio/Sink` (recording one is that output's loopback; `system` is what a meeting
    /// wants). `name` is the endpoint id string (`{0.0.1.00000000}.{guid}`), stable across
    /// reboots, what the UI saves and `--target` takes; `description` the FriendlyName; `id` a
    /// hash of the endpoint id (`info::device_ids`). Inputs and outputs have different
    /// endpoint ids, so a headset listed as both never shares an id.
    pub fn devices() -> Result<Vec<Device>> {
        let _com = Com::init()?;
        let enumerator = com::enumerator()?;
        let default_in = wasapi::default_endpoint_id(&enumerator, true);
        let default_out = wasapi::default_endpoint_id(&enumerator, false);
        let mut endpoints = wasapi::endpoints(&enumerator, true)?;
        endpoints.extend(wasapi::endpoints(&enumerator, false)?);
        let ids = device_ids(&endpoints.iter().map(|e| e.id.clone()).collect::<Vec<_>>());
        let mut out = vec![system_entry()];
        for (e, id) in endpoints.into_iter().zip(ids) {
            let default = if e.capture {
                default_in.as_deref() == Some(e.id.as_str())
            } else {
                default_out.as_deref() == Some(e.id.as_str())
            };
            out.push(Device {
                id,
                name: e.id,
                description: e.name,
                media_class: if e.capture {
                    "Audio/Source"
                } else {
                    "Audio/Sink"
                }
                .to_string(),
                is_monitor: false,
                is_echo_cancelled: false,
                default,
            });
        }
        Ok(out)
    }

    /// Open `--target`: "system", an input endpoint id (a microphone, through the Voice Capture
    /// DSP when `voice_processing` is set) or an output endpoint id (its loopback).
    pub fn open(target: &str, voice_processing: bool) -> Result<Box<dyn Source>> {
        if target == SYSTEM_TARGET {
            return Ok(Box::new(loopback::SystemAudio::open()?));
        }
        let capture = {
            let _com = Com::init()?;
            let enumerator = com::enumerator()?;
            let device = com::device_by_id(&enumerator, target)?;
            wasapi::is_capture(&device)
                .ok()
                .or_else(|| info::endpoint_flow(target).map(|f| f == info::Flow::Capture))
        };
        match capture {
            Some(false) if voice_processing => anyhow::bail!(
                "--voice-processing applies to a microphone, and {target:?} is an output"
            ),
            Some(false) => Ok(Box::new(loopback::SystemAudio::open_endpoint(target)?)),
            _ if voice_processing => Ok(Box::new(voice::VoiceMicrophone::open(target)?)),
            _ => Ok(Box::new(mic::Microphone::open(target)?)),
        }
    }

    const CURRENT_VERSION: &str = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion";
    const MIC_CONSENT: &str = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone";

    /// The OS build (`CurrentBuildNumber`), None when unreadable.
    pub fn build() -> Option<u32> {
        com::reg_string(HKEY_LOCAL_MACHINE, CURRENT_VERSION, "CurrentBuildNumber")
            .and_then(|s| s.trim().parse().ok())
    }

    /// The Windows part of `doctor`.
    pub fn doctor_fields(report: &mut Map<String, Value>) {
        report.insert("sources".into(), json!(["fake", "device", "system"]));
        report.insert("real_capture".into(), json!(true));

        let build = build();
        let reg_u32 = |v: &str| com::reg_dword(HKEY_LOCAL_MACHINE, CURRENT_VERSION, v);
        report.insert(
            "windows_version".into(),
            json!(info::version_text(
                reg_u32("CurrentMajorVersionNumber"),
                reg_u32("CurrentMinorVersionNumber"),
                build,
                reg_u32("UBR"),
            )),
        );
        report.insert("windows_build".into(), json!(build));
        report.insert(
            "windows_display_version".into(),
            json!(com::reg_string(
                HKEY_LOCAL_MACHINE,
                CURRENT_VERSION,
                "DisplayVersion"
            )),
        );
        // ProductName says "Windows 10" on Windows 11 too; the build tells them apart (22000+).
        report.insert(
            "windows_product".into(),
            json!(com::reg_string(
                HKEY_LOCAL_MACHINE,
                CURRENT_VERSION,
                "ProductName"
            )),
        );

        // Process loopback: what the build promises, and whether it opens now.
        report.insert(
            "process_loopback_expected".into(),
            json!(info::process_loopback_expected(build)),
        );
        let probe = wasapi::probe_process_loopback();
        report.insert("process_loopback".into(), json!(probe.is_ok()));
        report.insert(
            "process_loopback_error".into(),
            json!(probe.err().map(|e| format!("{e:#}"))),
        );
        // Mac parity: "can the whole system's audio be recorded whichever output plays it".
        report.insert("taps_supported".into(), report["process_loopback"].clone());

        // Echo cancellation: the Voice Capture DSP created and configured (never started).
        let vp = voice::probe();
        report.insert("voice_processing".into(), json!(vp.is_ok()));
        report.insert(
            "voice_processing_error".into(),
            json!(vp.err().map(|e| format!("{e:#}"))),
        );

        // Microphone privacy (Settings > Privacy & security > Microphone).
        let machine = com::reg_string(HKEY_LOCAL_MACHINE, MIC_CONSENT, "Value");
        let user = com::reg_string(HKEY_CURRENT_USER, MIC_CONSENT, "Value");
        let desktop = com::reg_string(
            HKEY_CURRENT_USER,
            &format!(r"{MIC_CONSENT}\NonPackaged"),
            "Value",
        );
        report.insert(
            "mic_authorization".into(),
            json!(info::mic_authorization(
                machine.as_deref(),
                user.as_deref(),
                desktop.as_deref()
            )),
        );
        report.insert(
            "mic_consent".into(),
            json!({"machine": machine, "user": user, "desktop_apps": desktop}),
        );

        let (input, output) = match Com::init().and_then(|c| Ok((c, com::enumerator()?))) {
            Ok((_com, enumerator)) => (
                endpoint_json(&enumerator, true),
                endpoint_json(&enumerator, false),
            ),
            Err(_) => (Value::Null, Value::Null),
        };
        report.insert("default_input".into(), input);
        report.insert("default_output".into(), output);
    }

    fn endpoint_json(
        enumerator: &::windows::Win32::Media::Audio::IMMDeviceEnumerator,
        capture: bool,
    ) -> Value {
        let Some(device) = wasapi::default_endpoint(enumerator, capture) else {
            return Value::Null;
        };
        let id = com::endpoint_id(&device).ok();
        let format = wasapi::mix_format(&device);
        json!({
            "id": id.as_ref().map(|i| device_ids(std::slice::from_ref(i))[0]),
            "uid": id,
            "name": com::friendly_name(&device).ok(),
            "rate": format.as_ref().ok().map(|f| f.rate),
            "channels": format.as_ref().ok().map(|f| f.channels),
            "format": format.as_ref().ok().map(|f| f.sample.label()),
            "format_error": format.err().map(|e| format!("{e:#}")),
        })
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn the_device_list_starts_with_the_system_entry_and_has_the_shape() {
            let list = devices().unwrap();
            assert_eq!(list[0], system_entry());
            let mut ids: Vec<u32> = list.iter().map(|d| d.id).collect();
            ids.sort_unstable();
            ids.dedup();
            assert_eq!(ids.len(), list.len());
            for d in &list[1..] {
                assert!(info::endpoint_flow(&d.name).is_some(), "{d:?}");
                assert!(["Audio/Source", "Audio/Sink"].contains(&d.media_class.as_str()));
            }
        }

        #[test]
        fn the_doctor_fields_have_the_shape() {
            let mut m = Map::new();
            doctor_fields(&mut m);
            assert_eq!(m["real_capture"], json!(true));
            assert!(m["windows_build"].as_u64().unwrap() >= 19041);
            assert!(m["process_loopback"].is_boolean());
            assert!(m["voice_processing"].is_boolean());
            assert_eq!(
                m["voice_processing"] == json!(true),
                m["voice_processing_error"].is_null()
            );
            let auth = m["mic_authorization"].as_str().unwrap();
            assert!(
                ["authorized", "denied", "unknown"].contains(&auth),
                "{auth}"
            );
        }

        #[test]
        fn a_bogus_target_is_a_clear_error() {
            for voice_processing in [false, true] {
                let e = open("mnemosyne-no-such-device", voice_processing)
                    .err()
                    .expect("an error");
                assert!(e.to_string().contains("no audio endpoint"), "{e}");
            }
        }
    }
}
