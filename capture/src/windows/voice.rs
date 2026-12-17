//! The microphone through Windows' echo cancellation (`record --target <endpoint id>
//! --voice-processing`), the counterpart of macos/vpio.rs: the Voice Capture DSP
//! (`CLSID_CWMAudioAEC`, an `IMediaObject` configured through its `IPropertyStore`) in **source
//! mode**, where it opens the microphone and the speakers itself and hands back the microphone
//! with what the speakers play taken out. It turns noise down too. What comes out is the same
//! `Chunk`s mic.rs hands over, so the recorder, the resampler and the WAV writer do not change.
//!
//! Setup (as Microsoft's AecSDKDemo / AECMicArray samples do it):
//! - `MFPKEY_WMAAECMA_DMO_SOURCE_MODE` true, `MFPKEY_WMAAECMA_SYSTEM_MODE` = SINGLE_CHANNEL_AEC.
//! - `MFPKEY_WMAAECMA_DEVICE_INDEXES`: the chosen microphone's position among the active capture
//!   endpoints and the default output's among the active render endpoints, in
//!   `EnumAudioEndpoints` order (`aec.rs`). When the default output changes, the DSP is built
//!   again around the new one (the Mac follows the default output the same way).
//! - `MFPKEY_WMAAECMA_FEATURE_MODE` true, then AGC off (levels stay comparable to the plain
//!   microphone, as on the Mac) and noise suppression on. Either one failing is a `note`.
//! - The output type is 16 kHz mono 16-bit PCM, the most the DSP gives in source mode; the
//!   recorder resamples it to the file's rate (a `Chunk` carries its rate).
//!
//! A thread owns the DSP (COM objects stay on the thread that made them) and calls
//! `ProcessOutput` every 10 ms until it has nothing more. Where the DSP gives nothing, the
//! timeline (`timeline.rs`) fills silence so the file still grows in real time and lines up with
//! the system audio. When nothing plays on the speakers the DSP may answer
//! `WMAAECMA_E_NO_ACTIVE_RENDER_STREAM` and give no microphone audio at all: then a shared-mode
//! render stream that only ever carries digital silence (`AUDCLNT_BUFFERFLAGS_SILENT`, nothing
//! audible) is opened on the default output, as the Mac's unit renders silence to its output.
//!
//! If the DSP cannot be created or configured, opening fails as on the Mac (exit 1,
//! "cannot open the microphone ... with voice processing: ..."). `probe` is `doctor`'s check:
//! create and configure, never start.

use super::aec::{self, AEC_RATE};
use super::com::{self, Com};
use super::mic::{stopped, Msg};
use super::timeline::Timeline;
use super::wasapi;
use crate::source::{Chunk, Event, Source};
use anyhow::{anyhow, bail, Context, Result};
use std::mem::{size_of, ManuallyDrop};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use windows::core::{implement, Interface, GUID};
use windows::Win32::Foundation::{E_INVALIDARG, PROPERTYKEY, VARIANT_BOOL, VARIANT_TRUE};
use windows::Win32::Media::Audio::{
    eCapture, eRender, IAudioClient, IAudioRenderClient, IMMDeviceEnumerator,
    AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED, DEVICE_STATE_ACTIVE, WAVEFORMATEX,
};
use windows::Win32::Media::DxMediaObjects::{
    IMediaBuffer, IMediaBuffer_Impl, IMediaObject, DMO_MEDIA_TYPE, DMO_OUTPUT_DATA_BUFFER,
    DMO_OUTPUT_DATA_BUFFERF_INCOMPLETE,
};
use windows::Win32::System::Com::StructuredStorage::{
    PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0, PROPVARIANT_0_0_0,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoTaskMemFree, CLSCTX_ALL, CLSCTX_INPROC_SERVER,
};
use windows::Win32::System::Variant::{VARENUM, VT_BOOL, VT_I4};
use windows::Win32::UI::Shell::PropertiesSystem::IPropertyStore;

/// How long the device may be away while the DSP is built again (as mic.rs).
const REOPEN_ATTEMPTS: u32 = 25;
const REOPEN_PAUSE: Duration = Duration::from_millis(200);
const POLL: Duration = Duration::from_millis(10);
/// How often the default output is checked for a change (as loopback.rs).
const DEFAULT_POLL: Duration = Duration::from_millis(500);
/// No audio for this long though the DSP runs (and the silent output plays): it is built again.
const STALL: Duration = Duration::from_secs(3);
/// Rebuilds in a row that brought no audio, after which it only waits (as macos/vpio.rs).
const MAX_STALL_REBUILDS: u32 = 3;
/// The output buffer handed to `ProcessOutput`: one second at 16 kHz, 16-bit mono.
const BUFFER_BYTES: usize = AEC_RATE as usize * 2;

fn key(pid: u32) -> PROPERTYKEY {
    PROPERTYKEY {
        fmtid: GUID::from_u128(aec::WMAAECMA_FMTID),
        pid,
    }
}

/// A PROPVARIANT holding a plain value (it owns nothing, so it needs no clearing).
fn variant(vt: VARENUM, value: PROPVARIANT_0_0_0) -> PROPVARIANT {
    PROPVARIANT {
        Anonymous: PROPVARIANT_0 {
            Anonymous: ManuallyDrop::new(PROPVARIANT_0_0 {
                vt,
                wReserved1: 0,
                wReserved2: 0,
                wReserved3: 0,
                Anonymous: value,
            }),
        },
    }
}

fn int(v: i32) -> PROPVARIANT {
    variant(VT_I4, PROPVARIANT_0_0_0 { lVal: v })
}

fn boolean(v: bool) -> PROPVARIANT {
    let b = if v { VARIANT_TRUE } else { VARIANT_BOOL(0) };
    variant(VT_BOOL, PROPVARIANT_0_0_0 { boolVal: b })
}

fn set(store: &IPropertyStore, pid: u32, value: &PROPVARIANT) -> windows::core::Result<()> {
    // SAFETY: a key and a plain-value variant that live across the call.
    unsafe { store.SetValue(&key(pid), value) }
}

/// Every item of the active endpoints of one direction, in `EnumAudioEndpoints` order (the
/// DSP's device indexes), None where an id cannot be read.
fn endpoint_ids(enumerator: &IMMDeviceEnumerator, capture: bool) -> Result<Vec<Option<String>>> {
    let flow = if capture { eCapture } else { eRender };
    // SAFETY: COM calls on a live enumerator; indexes are below GetCount.
    unsafe {
        let all = enumerator.EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE)?;
        Ok((0..all.GetCount()?)
            .map(|i| all.Item(i).ok().and_then(|d| com::endpoint_id(&d).ok()))
            .collect())
    }
}

/// Which devices the DSP is pointed at.
#[derive(Debug, Clone)]
struct Devices {
    capture: i32,
    render: i32,
    /// The default output when the DSP was configured (None: there was none).
    render_id: Option<String>,
}

/// The microphone `mic` (an endpoint id; None: the default input) and the default output.
fn pick_devices(enumerator: &IMMDeviceEnumerator, mic: Option<&str>) -> Result<Devices> {
    let mic_id = match mic {
        Some(id) => Some(id.to_string()),
        None => wasapi::default_endpoint_id(enumerator, true),
    };
    let capture = match &mic_id {
        Some(id) => aec::device_index(&endpoint_ids(enumerator, true)?, id)
            .ok_or_else(|| anyhow!("the microphone {id:?} is not an active input"))?,
        None => aec::DEFAULT_DEVICE,
    };
    let render_id = wasapi::default_endpoint_id(enumerator, false);
    let render = render_id
        .as_deref()
        .and_then(|id| aec::device_index(&endpoint_ids(enumerator, false).ok()?, id))
        .unwrap_or(aec::DEFAULT_DEVICE);
    Ok(Devices {
        capture,
        render,
        render_id,
    })
}

/// Create the DSP and configure it for `devices`: source mode, single-channel AEC, AGC off,
/// noise suppression on, 16 kHz mono PCM out. Nothing is opened or started. What only makes it
/// work less well (AGC, noise suppression) goes to `notes`; anything else is an error.
fn configure(devices: &Devices, notes: &mut Vec<String>) -> Result<IMediaObject> {
    // SAFETY: COM is initialised on this thread (callers hold a `Com`).
    let dmo: IMediaObject = unsafe {
        CoCreateInstance(
            &GUID::from_u128(aec::CLSID_CWMAUDIOAEC),
            None,
            CLSCTX_INPROC_SERVER,
        )
    }
    .map_err(|e| anyhow!("Windows' Voice Capture DSP (CWMAudioAEC) is not available: {e}"))?;
    let store: IPropertyStore = dmo
        .cast()
        .map_err(|e| anyhow!("the Voice Capture DSP has no property store: {e}"))?;
    set(&store, aec::PID_DMO_SOURCE_MODE, &boolean(true)).context("setting source mode")?;
    set(&store, aec::PID_SYSTEM_MODE, &int(aec::SINGLE_CHANNEL_AEC))
        .context("setting single-channel echo cancellation")?;
    let indexes = aec::pack_device_indexes(devices.capture, devices.render);
    set(&store, aec::PID_DEVICE_INDEXES, &int(indexes)).with_context(|| {
        format!(
            "choosing the devices (microphone {}, speakers {})",
            devices.capture, devices.render
        )
    })?;
    let features = set(&store, aec::PID_FEATURE_MODE, &boolean(true));
    let (agc, ns) = match features {
        Ok(()) => (
            match set(&store, aec::PID_FEATR_AGC, &boolean(false)) {
                Ok(()) => "off".to_string(),
                Err(e) => format!("unchanged:{}", e.code()),
            },
            match set(&store, aec::PID_FEATR_NS, &int(1)) {
                Ok(()) => "on".to_string(),
                Err(e) => format!("unchanged:{}", e.code()),
            },
        ),
        Err(e) => {
            let why = format!("unchanged:feature_mode:{}", e.code());
            (why.clone(), why)
        }
    };
    let wf = WAVEFORMATEX {
        wFormatTag: super::format::TAG_PCM,
        nChannels: 1,
        nSamplesPerSec: AEC_RATE,
        nAvgBytesPerSec: AEC_RATE * 2,
        nBlockAlign: 2,
        wBitsPerSample: 16,
        cbSize: 0,
    };
    let mt = DMO_MEDIA_TYPE {
        majortype: GUID::from_u128(aec::MEDIATYPE_AUDIO),
        subtype: GUID::from_u128(aec::MEDIASUBTYPE_PCM),
        bFixedSizeSamples: true.into(),
        bTemporalCompression: false.into(),
        lSampleSize: 2,
        formattype: GUID::from_u128(aec::FORMAT_WAVEFORMATEX),
        pUnk: ManuallyDrop::new(None),
        cbFormat: size_of::<WAVEFORMATEX>() as u32,
        pbFormat: (&wf as *const WAVEFORMATEX).cast_mut().cast(),
    };
    // SAFETY: `mt` and the format it points at live across the call; the DSP copies them.
    unsafe { dmo.SetOutputType(0, Some(&mt), 0) }
        .map_err(|e| anyhow!("setting the output format (PCM 16-bit mono {AEC_RATE} Hz): {e}"))?;
    notes.push(format!(
        "source=mic voice_processing=true engine=voice_capture_dsp rate={AEC_RATE} \
         capture_index={} render_index={} output={:?} agc={agc} ns={ns}",
        devices.capture,
        devices.render,
        devices.render_id.as_deref().unwrap_or("default"),
    ));
    Ok(dmo)
}

/// Whether the DSP can be created and configured here, for `doctor`: the default input and
/// output, nothing started or recorded. Err says why not.
pub fn probe() -> Result<()> {
    let _com = Com::init()?;
    let enumerator = com::enumerator()?;
    let devices = pick_devices(&enumerator, None)?;
    let dmo = configure(&devices, &mut Vec::new())?;
    drop(dmo);
    Ok(())
}

/// The buffer `ProcessOutput` writes into: fixed capacity, never reallocated, so the pointer it
/// hands out stays valid.
#[implement(IMediaBuffer)]
struct Buffer {
    data: Mutex<Vec<u8>>,
    len: AtomicU32,
}

impl Buffer {
    fn new(capacity: usize) -> Self {
        Self {
            data: Mutex::new(vec![0; capacity]),
            len: AtomicU32::new(0),
        }
    }
}

impl IMediaBuffer_Impl for Buffer_Impl {
    fn SetLength(&self, cblength: u32) -> windows::core::Result<()> {
        if cblength > self.GetMaxLength()? {
            return Err(E_INVALIDARG.into());
        }
        self.len.store(cblength, Ordering::SeqCst);
        Ok(())
    }

    fn GetMaxLength(&self) -> windows::core::Result<u32> {
        let n = self.data.lock().map(|d| d.len()).unwrap_or(0);
        Ok(n as u32)
    }

    fn GetBufferAndLength(
        &self,
        ppbuffer: *mut *mut u8,
        pcblength: *mut u32,
    ) -> windows::core::Result<()> {
        // SAFETY: out-pointers from the caller, each checked for null. The Vec is never resized,
        // so its pointer stays valid for as long as the buffer lives.
        unsafe {
            if !ppbuffer.is_null() {
                let mut data = self.data.lock().map_err(|_| E_INVALIDARG)?;
                *ppbuffer = data.as_mut_ptr();
            }
            if !pcblength.is_null() {
                *pcblength = self.len.load(Ordering::SeqCst);
            }
        }
        Ok(())
    }
}

/// Everything the DSP has now, as 16-bit PCM bytes. An error is the DSP's
/// (`WMAAECMA_E_NO_ACTIVE_RENDER_STREAM`, or a device that went away).
fn drain(dmo: &IMediaObject, buffer: &IMediaBuffer) -> windows::core::Result<Vec<u8>> {
    let mut out = Vec::new();
    loop {
        // SAFETY: COM calls on live objects; the output struct's buffer reference is released
        // after the call whatever it returned; GetBufferAndLength's pointer is valid for `n`
        // bytes (our own Buffer).
        unsafe {
            buffer.SetLength(0)?;
            let mut slot = [DMO_OUTPUT_DATA_BUFFER {
                pBuffer: ManuallyDrop::new(Some(buffer.clone())),
                dwStatus: 0,
                rtTimestamp: 0,
                rtTimelength: 0,
            }];
            let mut status = 0u32;
            let result = dmo.ProcessOutput(0, &mut slot, &mut status);
            let flags = slot[0].dwStatus;
            ManuallyDrop::drop(&mut slot[0].pBuffer);
            result?;
            let mut p: *mut u8 = std::ptr::null_mut();
            let mut n = 0u32;
            buffer.GetBufferAndLength(Some(&mut p), Some(&mut n))?;
            if n > 0 && !p.is_null() {
                out.extend_from_slice(std::slice::from_raw_parts(p, n as usize));
            }
            if flags & (DMO_OUTPUT_DATA_BUFFERF_INCOMPLETE.0 as u32) == 0 || n == 0 {
                break;
            }
        }
    }
    Ok(out)
}

/// A shared-mode stream on the default output that only ever carries digital silence: it gives
/// the DSP an active render stream to take its echo reference from. Nothing audible plays.
struct SilentOutput {
    client: IAudioClient,
    render: IAudioRenderClient,
    frames: u32,
}

impl SilentOutput {
    fn open(enumerator: &IMMDeviceEnumerator) -> Result<Self> {
        let device = wasapi::default_endpoint(enumerator, false)
            .ok_or_else(|| anyhow!("no output device"))?;
        // SAFETY: COM calls on a live device; the mix format is freed after Initialize.
        unsafe {
            let client: IAudioClient = device.Activate(CLSCTX_ALL, None)?;
            let p = client.GetMixFormat()?;
            let init = client.Initialize(AUDCLNT_SHAREMODE_SHARED, 0, 2_000_000, 0, p, None);
            CoTaskMemFree(Some(p as *const _));
            init?;
            let frames = client.GetBufferSize()?;
            let render: IAudioRenderClient = client.GetService()?;
            let out = Self {
                client,
                render,
                frames,
            };
            out.feed()?;
            out.client.Start()?;
            Ok(out)
        }
    }

    /// Top the buffer up with silence.
    fn feed(&self) -> windows::core::Result<()> {
        // SAFETY: GetBuffer/ReleaseBuffer in pairs on a live render client; the SILENT flag means
        // the buffer's contents are never read.
        unsafe {
            let n = self.frames.saturating_sub(self.client.GetCurrentPadding()?);
            if n > 0 {
                self.render.GetBuffer(n)?;
                self.render
                    .ReleaseBuffer(n, AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)?;
            }
        }
        Ok(())
    }
}

impl Drop for SilentOutput {
    fn drop(&mut self) {
        // SAFETY: a live client.
        let _ = unsafe { self.client.Stop() };
    }
}

/// A started DSP. Its streaming resources (the devices it opened) are freed on drop.
struct Running {
    dmo: IMediaObject,
    buffer: IMediaBuffer,
    render_id: Option<String>,
    silent: Option<SilentOutput>,
    silent_failed: bool,
}

impl Running {
    fn open(mic: &str, notes: &mut Vec<String>) -> Result<Self> {
        let enumerator = com::enumerator()?;
        let devices = pick_devices(&enumerator, Some(mic))?;
        let dmo = configure(&devices, notes)?;
        // SAFETY: a configured DSP; in source mode this opens the microphone and the speakers.
        unsafe { dmo.AllocateStreamingResources() }
            .map_err(|e| anyhow!("cannot start the Voice Capture DSP: {e}"))?;
        Ok(Self {
            dmo,
            buffer: Buffer::new(BUFFER_BYTES).into(),
            render_id: devices.render_id,
            silent: None,
            silent_failed: false,
        })
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.silent = None;
        // SAFETY: a DSP whose AllocateStreamingResources succeeded.
        let _ = unsafe { self.dmo.FreeStreamingResources() };
    }
}

/// The microphone through the Voice Capture DSP.
pub struct VoiceMicrophone {
    name: String,
    rx: Receiver<Msg>,
    /// Dropping it tells the DSP thread to stop.
    _stop: Sender<()>,
}

impl VoiceMicrophone {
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
            .name("voice-processing".into())
            .spawn(move || drive(id_owned, tx, stop_rx, ready_tx))
            .map_err(|e| anyhow!("cannot start the voice-processing thread: {e}"))?;
        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(e)) => bail!("cannot open the microphone {name:?} with voice processing: {e}"),
            Err(_) => {
                bail!("cannot open the microphone {name:?} with voice processing: the thread ended")
            }
        }
        Ok(Self {
            name: format!("{name} ({id}, voice processing)"),
            rx,
            _stop: stop_tx,
        })
    }
}

impl Source for VoiceMicrophone {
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

fn send_audio(tx: &Sender<Msg>, data: Vec<f32>) {
    if !data.is_empty() {
        let _ = tx.send(Msg::Audio(Chunk {
            source: "mic",
            rate: AEC_RATE,
            channels: 1,
            data,
        }));
    }
}

fn send_silence(tx: &Sender<Msg>, frames: u64) {
    if frames > 0 {
        send_audio(tx, vec![0.0; frames as usize]);
    }
}

/// Owns the DSP. Ends when `stop` is dropped or the device fails for good.
fn drive(mic: String, tx: Sender<Msg>, stop: Receiver<()>, ready: Sender<Result<(), String>>) {
    let _com = match Com::init() {
        Ok(c) => c,
        Err(e) => {
            let _ = ready.send(Err(format!("{e:#}")));
            return;
        }
    };
    let mut timeline = Timeline::new(com::qpc_now(), AEC_RATE);
    let mut ready = Some(ready);
    let mut attempts = 0u32;
    let mut stall_rebuilds = 0u32;
    loop {
        let mut notes = Vec::new();
        let mut running = match Running::open(&mic, &mut notes) {
            Ok(r) => r,
            Err(e) => {
                let e = format!("{e:#}");
                if let Some(ready) = ready.take() {
                    let _ = ready.send(Err(e));
                    return;
                }
                attempts += 1;
                if attempts >= REOPEN_ATTEMPTS {
                    let _ = tx.send(Msg::Failed(format!(
                        "cannot open the device with voice processing again after {attempts} tries: {e}"
                    )));
                    return;
                }
                if stopped(&stop) {
                    return;
                }
                std::thread::sleep(REOPEN_PAUSE);
                send_silence(&tx, timeline.idle(com::qpc_now()));
                continue;
            }
        };
        if let Some(ready) = ready.take() {
            let _ = ready.send(Ok(()));
        } else {
            notes.push(format!(
                "source=mic reopened=true attempts={}",
                attempts + 1
            ));
        }
        for note in notes {
            let _ = tx.send(Msg::Note(note));
        }
        attempts = 0;
        timeline.reopened();
        let started = Instant::now();
        let mut last_audio: Option<Instant> = None;
        let mut default_checked = Instant::now();
        let reason = loop {
            if stopped(&stop) {
                return;
            }
            std::thread::sleep(POLL);
            if let Some(silent) = &running.silent {
                if let Err(e) = silent.feed() {
                    let _ = tx.send(Msg::Note(format!(
                        "source=mic silent_output=ended error=\"{}\"",
                        e.message()
                    )));
                    running.silent = None;
                }
            }
            match drain(&running.dmo, &running.buffer) {
                Ok(bytes) if !bytes.is_empty() => {
                    let samples = aec::s16_to_f32(&bytes);
                    let frames = samples.len() as u32;
                    let at = com::qpc_now() - f64::from(frames) / f64::from(AEC_RATE);
                    send_silence(&tx, timeline.packet(Some(at), frames, false));
                    send_audio(&tx, samples);
                    last_audio = Some(Instant::now());
                    stall_rebuilds = 0;
                }
                Ok(_) => send_silence(&tx, timeline.idle(com::qpc_now())),
                Err(e) if e.code().0 == aec::E_NO_ACTIVE_RENDER_STREAM => {
                    send_silence(&tx, timeline.idle(com::qpc_now()));
                    if running.silent.is_none() && !running.silent_failed {
                        let opened = com::enumerator().and_then(|en| SilentOutput::open(&en));
                        let note = match opened {
                            Ok(s) => {
                                running.silent = Some(s);
                                "source=mic no_render_stream=true silent_output=started".to_string()
                            }
                            Err(e) => {
                                running.silent_failed = true;
                                format!(
                                    "source=mic no_render_stream=true silent_output=failed error=\"{e:#}\""
                                )
                            }
                        };
                        let _ = tx.send(Msg::Note(note));
                    }
                }
                Err(e) => {
                    break format!(
                        "error=\"{}\" code={} invalidated={}",
                        e.message(),
                        e.code(),
                        com::is_invalidated(&e)
                    )
                }
            }
            let quiet_since = last_audio.unwrap_or(started);
            if quiet_since.elapsed() >= STALL && stall_rebuilds < MAX_STALL_REBUILDS {
                stall_rebuilds += 1;
                break "reason=stalled".to_string();
            }
            if default_checked.elapsed() >= DEFAULT_POLL {
                default_checked = Instant::now();
                let now = com::enumerator()
                    .ok()
                    .and_then(|en| wasapi::default_endpoint_id(&en, false));
                if now != running.render_id {
                    break "reason=default_output_changed".to_string();
                }
            }
        };
        drop(running);
        let _ = tx.send(Msg::Note(format!(
            "source=mic voice_processing_ended=true {reason}"
        )));
        std::thread::sleep(REOPEN_PAUSE);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_probe_answers_without_recording() {
        // Whether the DSP exists on this runner or not, the check must come back (and say why).
        if let Err(e) = probe() {
            assert!(!format!("{e:#}").is_empty());
        }
    }

    #[test]
    fn an_unknown_endpoint_is_a_clear_error() {
        let e = VoiceMicrophone::open("mnemosyne-no-such-device")
            .err()
            .expect("an error");
        assert!(e.to_string().contains("no audio endpoint"), "{e}");
    }

    #[test]
    fn the_buffer_keeps_its_length_within_its_capacity() {
        let buffer: IMediaBuffer = Buffer::new(8).into();
        // SAFETY: our own buffer; out-pointers on the stack.
        unsafe {
            assert_eq!(buffer.GetMaxLength().unwrap(), 8);
            buffer.SetLength(6).unwrap();
            assert!(buffer.SetLength(9).is_err());
            let mut p: *mut u8 = std::ptr::null_mut();
            let mut n = 0u32;
            buffer
                .GetBufferAndLength(Some(&mut p), Some(&mut n))
                .unwrap();
            assert!(!p.is_null());
            assert_eq!(n, 6);
        }
    }
}
