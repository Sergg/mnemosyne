//! System audio on Windows, the counterpart of macos/tap.rs.
//!
//! `--target system` records **process loopback** (`ActivateAudioInterfaceAsync` on
//! `VAD\Process_Loopback` with `PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE` on this
//! sidecar's pid): every process's audio, whichever output device it plays to, so switching to
//! a headset mid-call keeps the far end. It exists from build 20348 (Windows 11); where it
//! cannot be opened (Windows 10 22H2 is 19045), or it fails for good mid-recording, the
//! fallback is the classic loopback of the default output endpoint
//! (`AUDCLNT_STREAMFLAGS_LOOPBACK`), polled every half second for a new default and opened
//! again on it. `MNEMOSYNE_CAPTURE_LOOPBACK=output` forces the fallback (for testing it on
//! Windows 11).
//!
//! `--target <output endpoint id>` records that one output's loopback; it ends the recording
//! (exit 1) when the endpoint is away for about 5 s, as a microphone does.
//!
//! Loopback delivers no packets while nothing plays and none while a device is opened again:
//! `timeline.rs` fills those stretches with silence so the file grows in real time and stays as
//! long as the recording (the Mac's tap delivers zeros instead).

use super::com::{self, Com};
use super::mic::{stopped, Msg};
use super::timeline::Timeline;
use super::wasapi::{self, Stream};
use crate::source::{Chunk, Event, Source};
use anyhow::{anyhow, bail, Result};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender};
use std::time::{Duration, Instant};
use windows::Win32::Media::Audio::IMMDeviceEnumerator;

pub const NAME: &str = "System audio (all apps)";

const REOPEN_ATTEMPTS: u32 = 25;
const REOPEN_PAUSE: Duration = Duration::from_millis(200);
const DEFAULT_POLL: Duration = Duration::from_millis(500);
const POLL_MS: u32 = 10;
/// The rate of the silence handed over before any stream is open.
const IDLE_RATE: u32 = 48_000;

/// What is being recorded.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Mode {
    /// Process loopback: everything but this process tree.
    Process,
    /// Classic loopback of whatever the default output is.
    DefaultOutput,
    /// Classic loopback of this output endpoint.
    Endpoint(String),
}

/// Whether `MNEMOSYNE_CAPTURE_LOOPBACK=output` asks for the fallback.
fn forced_output_loopback() -> bool {
    std::env::var("MNEMOSYNE_CAPTURE_LOOPBACK")
        .map(|v| v.eq_ignore_ascii_case("output"))
        .unwrap_or(false)
}

pub struct SystemAudio {
    name: String,
    rx: Receiver<Msg>,
    _stop: Sender<()>,
}

impl SystemAudio {
    /// `--target system`.
    pub fn open() -> Result<Self> {
        Self::spawn(None, NAME.to_string())
    }

    /// `--target <output endpoint id>`.
    pub fn open_endpoint(id: &str) -> Result<Self> {
        let name = {
            let _com = Com::init()?;
            let enumerator = com::enumerator()?;
            let device = com::device_by_id(&enumerator, id)?;
            com::friendly_name(&device).unwrap_or_else(|_| id.to_string())
        };
        Self::spawn(Some(id.to_string()), format!("{name} ({id}, loopback)"))
    }

    fn spawn(endpoint: Option<String>, name: String) -> Result<Self> {
        let (tx, rx) = channel();
        let (stop_tx, stop_rx) = channel();
        let (ready_tx, ready_rx) = channel();
        std::thread::Builder::new()
            .name("system-audio".into())
            .spawn(move || drive(endpoint, tx, stop_rx, ready_tx))
            .map_err(|e| anyhow!("cannot start the system audio thread: {e}"))?;
        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(e)) => bail!("cannot record {name:?}: {e}"),
            Err(_) => bail!("cannot record {name:?}: the stream thread ended"),
        }
        Ok(Self {
            name,
            rx,
            _stop: stop_tx,
        })
    }
}

impl Source for SystemAudio {
    fn name(&self) -> String {
        self.name.clone()
    }

    fn next(&mut self, timeout: Duration) -> Result<Event> {
        match self.rx.recv_timeout(timeout) {
            Ok(Msg::Audio(chunk)) => Ok(Event::Audio(chunk)),
            Ok(Msg::Note(text)) => Ok(Event::Note(text)),
            Ok(Msg::Failed(why)) => Err(anyhow!("system audio: {why}")),
            Err(RecvTimeoutError::Timeout) => Ok(Event::Idle),
            Err(RecvTimeoutError::Disconnected) => Err(anyhow!("system audio: the stream ended")),
        }
    }
}

/// The stream for `mode`, and for the default output the endpoint id it is on (None: there is
/// no output device right now, which is not an error: silence is recorded).
fn open_mode(
    enumerator: &IMMDeviceEnumerator,
    mode: &Mode,
) -> Result<(Option<Stream>, Option<String>)> {
    match mode {
        Mode::Process => Ok((
            Some(Stream::open_process_loopback(std::process::id())?),
            None,
        )),
        Mode::DefaultOutput => {
            let Some(device) = wasapi::default_endpoint(enumerator, false) else {
                return Ok((None, None));
            };
            let id = com::endpoint_id(&device).ok();
            Ok((Some(Stream::open_device(&device, true)?), id))
        }
        Mode::Endpoint(id) => {
            let device = com::device_by_id(enumerator, id)?;
            if wasapi::is_capture(&device).unwrap_or(false) {
                bail!("the endpoint {id:?} is an input; give an output endpoint or \"system\"");
            }
            Ok((Some(Stream::open_device(&device, true)?), Some(id.clone())))
        }
    }
}

fn describe(enumerator: &IMMDeviceEnumerator, id: Option<&str>) -> String {
    let Some(id) = id else {
        return "none".to_string();
    };
    let name = com::device_by_id(enumerator, id)
        .ok()
        .and_then(|d| com::friendly_name(&d).ok())
        .unwrap_or_default();
    format!("\"{}\"", name.replace('"', "'"))
}

struct Driver {
    tx: Sender<Msg>,
    timeline: Timeline,
}

impl Driver {
    fn note(&self, text: String) {
        let _ = self.tx.send(Msg::Note(text));
    }

    fn silence(&self, frames: u64) {
        if frames == 0 {
            return;
        }
        let _ = self.tx.send(Msg::Audio(Chunk {
            source: "system",
            rate: self.timeline.rate(),
            channels: 1,
            data: vec![0.0; frames as usize],
        }));
    }

    fn idle(&mut self) {
        let n = self.timeline.idle(com::qpc_now());
        self.silence(n);
    }

    fn opened(&mut self, stream: &Stream) {
        self.timeline.reopened();
        self.timeline.set_rate(stream.format.rate);
    }
}

fn drive(
    endpoint: Option<String>,
    tx: Sender<Msg>,
    stop: Receiver<()>,
    ready: Sender<Result<(), String>>,
) {
    let _com = match Com::init() {
        Ok(c) => c,
        Err(e) => {
            let _ = ready.send(Err(format!("{e:#}")));
            return;
        }
    };
    let enumerator = match com::enumerator() {
        Ok(e) => e,
        Err(e) => {
            let _ = ready.send(Err(format!("{e:#}")));
            return;
        }
    };
    let mut d = Driver {
        tx,
        timeline: Timeline::new(com::qpc_now(), IDLE_RATE),
    };

    // The first stream: decides the mode, and whether the recording starts at all.
    let mut mode = match endpoint {
        Some(id) => Mode::Endpoint(id),
        None if forced_output_loopback() => Mode::DefaultOutput,
        None => Mode::Process,
    };
    let (mut stream, mut on) = match open_mode(&enumerator, &mode) {
        Ok(opened) => opened,
        Err(e) if mode == Mode::Process => {
            let why = format!("{e:#}");
            mode = Mode::DefaultOutput;
            match open_mode(&enumerator, &mode) {
                Ok(opened) => {
                    d.note(format!(
                        "source=system capture=output_loopback reason=\"{}\"",
                        why.replace('"', "'")
                    ));
                    opened
                }
                Err(e) => {
                    let _ = ready.send(Err(format!(
                        "process loopback: {why}; the default output's loopback: {e:#}"
                    )));
                    return;
                }
            }
        }
        Err(e) => {
            let _ = ready.send(Err(format!("{e:#}")));
            return;
        }
    };
    let _ = ready.send(Ok(()));
    match (&mode, &stream) {
        (Mode::Process, Some(s)) => d.note(format!(
            "source=system capture=process_loopback format=\"{}\"",
            s.format.text()
        )),
        (_, Some(s)) => d.note(format!(
            "source=system capture=output_loopback output={} format=\"{}\"",
            describe(&enumerator, on.as_deref()),
            s.format.text()
        )),
        (_, None) => d.note("source=system capture=output_loopback output=none".to_string()),
    }
    if let Some(s) = &stream {
        d.opened(s);
    }

    let mut failures = 0u32;
    let mut last_try = Instant::now();
    let mut last_default_check = Instant::now();
    loop {
        if stopped(&stop) {
            return;
        }
        match &stream {
            Some(s) => {
                s.wait(POLL_MS);
                match s.read() {
                    Ok(packets) if packets.is_empty() => d.idle(),
                    Ok(packets) => {
                        failures = 0;
                        let (rate, channels) = (s.format.rate, s.format.channels);
                        for p in packets {
                            let gap = d.timeline.packet(p.at, p.frames, p.discontinuity);
                            d.silence(gap);
                            let _ = d.tx.send(Msg::Audio(Chunk {
                                source: "system",
                                rate,
                                channels,
                                data: p.data,
                            }));
                        }
                    }
                    Err(e) => {
                        d.note(format!(
                            "source=system stream_ended=\"{}\" invalidated={}",
                            e.message().replace('"', "'"),
                            com::is_invalidated(&e)
                        ));
                        stream = None;
                        last_try = Instant::now();
                    }
                }
            }
            None => {
                std::thread::sleep(Duration::from_millis(u64::from(POLL_MS)));
                d.idle();
                if last_try.elapsed() >= REOPEN_PAUSE {
                    last_try = Instant::now();
                    match open_mode(&enumerator, &mode) {
                        Ok((Some(s), id)) => {
                            d.note(format!(
                                "source=system reopened=true output={} format=\"{}\"",
                                describe(&enumerator, id.as_deref()),
                                s.format.text()
                            ));
                            d.opened(&s);
                            stream = Some(s);
                            on = id;
                            failures = 0;
                        }
                        // No output device: silence, and look again later.
                        Ok((None, _)) => on = None,
                        Err(e) => {
                            failures += 1;
                            if failures >= REOPEN_ATTEMPTS {
                                match mode {
                                    Mode::Endpoint(_) => {
                                        let _ = d.tx.send(Msg::Failed(format!(
                                            "cannot open the endpoint again after {failures} tries: {e:#}"
                                        )));
                                        return;
                                    }
                                    Mode::Process => {
                                        d.note(format!(
                                            "source=system capture=output_loopback reason=\"process loopback failed {failures} times: {}\"",
                                            format!("{e:#}").replace('"', "'")
                                        ));
                                        mode = Mode::DefaultOutput;
                                        failures = 0;
                                    }
                                    // Keeps trying: the next default output may open.
                                    Mode::DefaultOutput => failures = 0,
                                }
                            }
                        }
                    }
                }
            }
        }
        // The fallback follows the default output device.
        if mode == Mode::DefaultOutput && last_default_check.elapsed() >= DEFAULT_POLL {
            last_default_check = Instant::now();
            let now_default = wasapi::default_endpoint_id(&enumerator, false);
            if now_default != on {
                d.note(format!(
                    "source=system reason=default_output_changed output={}",
                    describe(&enumerator, now_default.as_deref())
                ));
                stream = None;
                on = now_default;
                // Open the new one at once, not after the pause.
                last_try = Instant::now()
                    .checked_sub(REOPEN_PAUSE)
                    .unwrap_or_else(Instant::now);
            }
        }
    }
}
