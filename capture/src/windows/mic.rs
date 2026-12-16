//! The microphone: a WASAPI shared-mode capture stream on the endpoint with the given id, owned
//! by a thread of its own (COM objects stay on the thread that made them). When the endpoint
//! goes away or changes its format (a Bluetooth headset switching to the hands-free profile),
//! WASAPI says AUDCLNT_E_DEVICE_INVALIDATED: the stream is opened again, at the new mix format,
//! and the recorder sees a `rate_change`. A device away for longer ends the recording with an
//! error (exit 1), as on the Mac.

use super::com::{self, Com};
use super::wasapi::{self, Stream};
use crate::source::{Chunk, Event, Source};
use anyhow::{anyhow, bail, Result};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender, TryRecvError};
use std::time::Duration;

/// How long the device may be away while its stream is opened again (as macos/mic.rs).
const REOPEN_ATTEMPTS: u32 = 25;
const REOPEN_PAUSE: Duration = Duration::from_millis(200);
const POLL_MS: u32 = 10;

pub(super) enum Msg {
    Audio(Chunk),
    Note(String),
    Failed(String),
}

pub struct Microphone {
    name: String,
    rx: Receiver<Msg>,
    /// Dropping it tells the stream thread to stop.
    _stop: Sender<()>,
}

impl Microphone {
    pub fn open(id: &str) -> Result<Self> {
        let name = {
            let _com = Com::init()?;
            let enumerator = com::enumerator()?;
            let device = com::device_by_id(&enumerator, id)?;
            if !wasapi::is_capture(&device).unwrap_or(false) {
                bail!("the endpoint {id:?} is an output, not a microphone");
            }
            com::friendly_name(&device).unwrap_or_else(|_| id.to_string())
        };
        let (tx, rx) = channel();
        let (stop_tx, stop_rx) = channel();
        let (ready_tx, ready_rx) = channel();
        let id_owned = id.to_string();
        std::thread::Builder::new()
            .name("microphone".into())
            .spawn(move || drive(id_owned, tx, stop_rx, ready_tx))
            .map_err(|e| anyhow!("cannot start the microphone thread: {e}"))?;
        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(e)) => bail!("cannot open the microphone {name:?}: {e}"),
            Err(_) => bail!("cannot open the microphone {name:?}: the stream thread ended"),
        }
        Ok(Self {
            name: format!("{name} ({id})"),
            rx,
            _stop: stop_tx,
        })
    }
}

impl Source for Microphone {
    fn name(&self) -> String {
        self.name.clone()
    }

    fn next(&mut self, timeout: Duration) -> Result<Event> {
        match self.rx.recv_timeout(timeout) {
            Ok(Msg::Audio(chunk)) => Ok(Event::Audio(chunk)),
            Ok(Msg::Note(text)) => Ok(Event::Note(text)),
            Ok(Msg::Failed(why)) => Err(anyhow!("microphone: {why}")),
            Err(RecvTimeoutError::Timeout) => Ok(Event::Idle),
            Err(RecvTimeoutError::Disconnected) => Err(anyhow!("microphone: the stream ended")),
        }
    }
}

fn open_stream(id: &str) -> Result<Stream, String> {
    let enumerator = com::enumerator().map_err(|e| format!("{e:#}"))?;
    let device = com::device_by_id(&enumerator, id).map_err(|e| format!("{e:#}"))?;
    Stream::open_device(&device, false).map_err(|e| format!("{e:#}"))
}

/// Owns the stream. Ends when `stop` is dropped or the device fails for good.
fn drive(id: String, tx: Sender<Msg>, stop: Receiver<()>, ready: Sender<Result<(), String>>) {
    let _com = match Com::init() {
        Ok(c) => c,
        Err(e) => {
            let _ = ready.send(Err(format!("{e:#}")));
            return;
        }
    };
    let mut ready = Some(ready);
    let mut attempts = 0u32;
    loop {
        let stream = match open_stream(&id) {
            Ok(s) => s,
            Err(e) => {
                attempts += 1;
                if let Some(ready) = ready.take() {
                    let _ = ready.send(Err(e));
                    return;
                }
                if attempts >= REOPEN_ATTEMPTS {
                    let _ = tx.send(Msg::Failed(format!(
                        "cannot open the device again after {attempts} tries: {e}"
                    )));
                    return;
                }
                if stopped(&stop) {
                    return;
                }
                std::thread::sleep(REOPEN_PAUSE);
                continue;
            }
        };
        if let Some(ready) = ready.take() {
            let _ = ready.send(Ok(()));
        } else {
            let _ = tx.send(Msg::Note(format!(
                "source=mic reopened=true attempts={} format=\"{}\"",
                attempts + 1,
                stream.format.text()
            )));
        }
        attempts = 0;
        let (rate, channels) = (stream.format.rate, stream.format.channels);
        let error = loop {
            if stopped(&stop) {
                return;
            }
            stream.wait(POLL_MS);
            match stream.read() {
                Ok(packets) => {
                    for p in packets {
                        let _ = tx.send(Msg::Audio(Chunk {
                            source: "mic",
                            rate,
                            channels,
                            data: p.data,
                        }));
                    }
                }
                Err(e) => break e,
            }
        };
        drop(stream);
        let _ = tx.send(Msg::Note(format!(
            "source=mic stream_ended=\"{}\" invalidated={}",
            error.message(),
            com::is_invalidated(&error)
        )));
        std::thread::sleep(REOPEN_PAUSE);
    }
}

/// The owner asked to stop (or went away).
pub(super) fn stopped(stop: &Receiver<()>) -> bool {
    !matches!(stop.try_recv(), Err(TryRecvError::Empty))
}
