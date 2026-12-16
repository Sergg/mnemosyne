//! WASAPI: the endpoints and one shared-mode capture stream, which is a microphone, the
//! loopback of an output endpoint, or the process loopback of the whole system
//! (`ActivateAudioInterfaceAsync` on `VAD\Process_Loopback`). The stream is polled: WASAPI's
//! buffer holds 200 ms and the owner reads it every 10 ms. Every object here belongs to the
//! thread that made it (the owner's thread, with COM initialised).

use super::com::{self, Com};
use super::format::{Format, TAG_EXTENSIBLE, TAG_FLOAT};
use anyhow::{anyhow, bail, Context, Result};
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::Mutex;
use std::time::Duration;
use windows::core::{implement, Interface, Ref, HRESULT};
use windows::Win32::Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0};
use windows::Win32::Media::Audio::{
    eCapture, eConsole, eRender, ActivateAudioInterfaceAsync, EDataFlow,
    IActivateAudioInterfaceAsyncOperation, IActivateAudioInterfaceCompletionHandler,
    IActivateAudioInterfaceCompletionHandler_Impl, IAudioCaptureClient, IAudioClient, IMMDevice,
    IMMDeviceEnumerator, IMMEndpoint, AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY,
    AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM,
    AUDCLNT_STREAMFLAGS_EVENTCALLBACK, AUDCLNT_STREAMFLAGS_LOOPBACK,
    AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY, AUDIOCLIENT_ACTIVATION_PARAMS,
    AUDIOCLIENT_ACTIVATION_PARAMS_0, AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
    AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS, DEVICE_STATE_ACTIVE,
    PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE, VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
    WAVEFORMATEX, WAVEFORMATEXTENSIBLE,
};
use windows::Win32::System::Com::StructuredStorage::{
    PROPVARIANT, PROPVARIANT_0, PROPVARIANT_0_0, PROPVARIANT_0_0_0,
};
use windows::Win32::System::Com::{CoTaskMemFree, BLOB, CLSCTX_ALL};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};
use windows::Win32::System::Variant::VT_BLOB;

/// The stream's buffer, in 100-ns units: 200 ms.
const BUFFER_HNS: i64 = 2_000_000;
/// How long process loopback's activation may take before it counts as failed.
const ACTIVATION_TIMEOUT: Duration = Duration::from_secs(5);

/// One endpoint as `devices` and `doctor` show it.
#[derive(Debug, Clone)]
pub struct Endpoint {
    pub id: String,
    pub name: String,
    pub capture: bool,
}

/// The active endpoints of one direction.
pub fn endpoints(enumerator: &IMMDeviceEnumerator, capture: bool) -> Result<Vec<Endpoint>> {
    let flow = if capture { eCapture } else { eRender };
    // SAFETY: COM calls on a live enumerator; indexes are below GetCount.
    unsafe {
        let all = enumerator.EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE)?;
        let mut out = Vec::new();
        for i in 0..all.GetCount()? {
            let Ok(device) = all.Item(i) else { continue };
            let Ok(id) = com::endpoint_id(&device) else {
                continue;
            };
            if id.is_empty() {
                continue;
            }
            let name = com::friendly_name(&device).unwrap_or_else(|_| id.clone());
            out.push(Endpoint { id, name, capture });
        }
        Ok(out)
    }
}

/// The default endpoint of a direction (the console role, what the Sound settings show), or
/// None when there is none (no output device at all).
pub fn default_endpoint(enumerator: &IMMDeviceEnumerator, capture: bool) -> Option<IMMDevice> {
    let flow = if capture { eCapture } else { eRender };
    // SAFETY: a COM call on a live enumerator.
    unsafe { enumerator.GetDefaultAudioEndpoint(flow, eConsole) }.ok()
}

pub fn default_endpoint_id(enumerator: &IMMDeviceEnumerator, capture: bool) -> Option<String> {
    default_endpoint(enumerator, capture).and_then(|d| com::endpoint_id(&d).ok())
}

/// Whether an endpoint is an input (capture) one.
pub fn is_capture(device: &IMMDevice) -> Result<bool> {
    let endpoint: IMMEndpoint = device.cast()?;
    // SAFETY: a COM call on a live endpoint.
    let flow: EDataFlow = unsafe { endpoint.GetDataFlow()? };
    Ok(flow == eCapture)
}

/// An endpoint's shared-mode mix format (what a stream on it delivers).
pub fn mix_format(device: &IMMDevice) -> Result<Format> {
    // SAFETY: Activate on a live device; the format is freed after it is read.
    unsafe {
        let client: IAudioClient = device.Activate(CLSCTX_ALL, None)?;
        let p = client.GetMixFormat()?;
        let f = read_format(p);
        CoTaskMemFree(Some(p as *const _));
        f
    }
}

/// A WAVEFORMATEX(TENSIBLE) as a `Format`.
///
/// # Safety
/// `p` points at a valid WAVEFORMATEX whose `cbSize` extra bytes follow it.
unsafe fn read_format(p: *const WAVEFORMATEX) -> Result<Format> {
    let wf = unsafe { std::ptr::read_unaligned(p) };
    let sub = if wf.wFormatTag == TAG_EXTENSIBLE && wf.cbSize >= 22 {
        let ext = unsafe { std::ptr::read_unaligned(p as *const WAVEFORMATEXTENSIBLE) };
        Some(ext.SubFormat.data1)
    } else {
        None
    };
    Format::describe(
        wf.wFormatTag,
        sub,
        wf.wBitsPerSample,
        wf.nChannels,
        wf.nSamplesPerSec,
        wf.nBlockAlign,
    )
    .map_err(|e| anyhow!("{e}"))
}

/// One packet out of the stream.
pub struct Packet {
    /// Interleaved, `format.channels` channels.
    pub data: Vec<f32>,
    pub frames: u32,
    /// When its first frame was captured (QPC seconds), when WASAPI said.
    pub at: Option<f64>,
    pub discontinuity: bool,
}

/// A started capture stream. Stopped and its event closed on drop.
pub struct Stream {
    client: IAudioClient,
    capture: IAudioCaptureClient,
    pub format: Format,
    event: Option<HANDLE>,
}

impl Stream {
    /// A microphone (`loopback` false) or what an output endpoint plays (`loopback` true).
    pub fn open_device(device: &IMMDevice, loopback: bool) -> Result<Self> {
        // SAFETY: COM calls on a live device; the mix format is freed after Initialize.
        unsafe {
            let client: IAudioClient = device
                .Activate(CLSCTX_ALL, None)
                .context("cannot activate the endpoint")?;
            let p = client.GetMixFormat().context("no mix format")?;
            let format = read_format(p);
            // Loopback streams get no buffer events on older Windows 10: they are polled.
            let flags = if loopback {
                AUDCLNT_STREAMFLAGS_LOOPBACK
            } else {
                AUDCLNT_STREAMFLAGS_EVENTCALLBACK
            };
            let init = client.Initialize(AUDCLNT_SHAREMODE_SHARED, flags, BUFFER_HNS, 0, p, None);
            CoTaskMemFree(Some(p as *const _));
            let format = format?;
            init.context("cannot initialise the stream")?;
            Self::start(client, format, !loopback)
        }
    }

    /// Every process's audio but this process tree's (`exclude_pid`), whichever device it plays
    /// to: process loopback, Windows build 20348 and later. The format is ours to choose
    /// (process loopback has no mix format): 48 kHz stereo float, converted by WASAPI.
    pub fn open_process_loopback(exclude_pid: u32) -> Result<Self> {
        let client = activate_process_loopback(exclude_pid)?;
        let mut last = None;
        for (tag, bits) in [(TAG_FLOAT, 32u16), (super::format::TAG_PCM, 16)] {
            let channels = 2u16;
            let rate = 48_000u32;
            let block = channels * bits / 8;
            let wf = WAVEFORMATEX {
                wFormatTag: tag,
                nChannels: channels,
                nSamplesPerSec: rate,
                nAvgBytesPerSec: rate * u32::from(block),
                nBlockAlign: block,
                wBitsPerSample: bits,
                cbSize: 0,
            };
            let flags = AUDCLNT_STREAMFLAGS_LOOPBACK
                | AUDCLNT_STREAMFLAGS_EVENTCALLBACK
                | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
                | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
            // SAFETY: a valid format on the stack for the duration of the call.
            match unsafe {
                client.Initialize(AUDCLNT_SHAREMODE_SHARED, flags, BUFFER_HNS, 0, &wf, None)
            } {
                Ok(()) => {
                    let format = Format::describe(tag, None, bits, channels, rate, block)
                        .map_err(|e| anyhow!("{e}"))?;
                    return Self::start(client, format, true);
                }
                Err(e) => last = Some(e),
            }
        }
        Err(anyhow!(
            "cannot initialise the process loopback stream: {}",
            last.map(|e| e.to_string()).unwrap_or_default()
        ))
    }

    fn start(client: IAudioClient, format: Format, use_event: bool) -> Result<Self> {
        // SAFETY: COM calls on an initialised client; the event handle is closed on drop.
        unsafe {
            let event = if use_event {
                let e = CreateEventW(None, false, false, None).context("cannot create an event")?;
                if let Err(err) = client.SetEventHandle(e) {
                    let _ = CloseHandle(e);
                    return Err(anyhow!("cannot set the stream's event: {err}"));
                }
                Some(e)
            } else {
                None
            };
            let capture: IAudioCaptureClient = match client.GetService() {
                Ok(c) => c,
                Err(e) => {
                    if let Some(h) = event {
                        let _ = CloseHandle(h);
                    }
                    bail!("no capture client: {e}");
                }
            };
            let stream = Self {
                client,
                capture,
                format,
                event,
            };
            stream.client.Start().context("cannot start the stream")?;
            Ok(stream)
        }
    }

    /// Wait up to `ms` for the next buffer (the event, or plain sleep for a polled stream).
    pub fn wait(&self, ms: u32) {
        match self.event {
            // SAFETY: a live event handle owned by this stream.
            Some(h) => {
                let r = unsafe { WaitForSingleObject(h, ms) };
                let _ = r == WAIT_OBJECT_0;
            }
            None => std::thread::sleep(Duration::from_millis(u64::from(ms))),
        }
    }

    /// Every packet waiting now. An error is the stream's (`AUDCLNT_E_DEVICE_INVALIDATED` when
    /// the device went away or changed its format).
    pub fn read(&self) -> windows::core::Result<Vec<Packet>> {
        let mut out = Vec::new();
        // SAFETY: GetBuffer's pointer is valid for `frames * block_align` bytes until
        // ReleaseBuffer, which is called for every successful GetBuffer.
        unsafe {
            while self.capture.GetNextPacketSize()? > 0 {
                let mut data: *mut u8 = std::ptr::null_mut();
                let mut frames = 0u32;
                let mut flags = 0u32;
                let mut qpc = 0u64;
                self.capture
                    .GetBuffer(&mut data, &mut frames, &mut flags, None, Some(&mut qpc))?;
                let n = frames as usize;
                let samples =
                    if flags & (AUDCLNT_BUFFERFLAGS_SILENT.0 as u32) != 0 || data.is_null() {
                        vec![0.0; n * usize::from(self.format.channels)]
                    } else {
                        let bytes = std::slice::from_raw_parts(data, n * self.format.block_align);
                        self.format.to_f32(bytes, n)
                    };
                self.capture.ReleaseBuffer(frames)?;
                if frames == 0 {
                    continue;
                }
                out.push(Packet {
                    data: samples,
                    frames,
                    at: com::qpc_position_secs(qpc),
                    discontinuity: flags & (AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY.0 as u32) != 0,
                });
            }
        }
        Ok(out)
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        // SAFETY: the client is live; the handle is ours.
        unsafe {
            let _ = self.client.Stop();
            if let Some(h) = self.event.take() {
                let _ = CloseHandle(h);
            }
        }
    }
}

/// Tells the waiting thread that activation finished. Agile (windows-rs implements
/// IAgileObject for `#[implement]` types), as ActivateAudioInterfaceAsync requires.
#[implement(IActivateAudioInterfaceCompletionHandler)]
struct Activated {
    done: Mutex<Option<SyncSender<()>>>,
}

impl IActivateAudioInterfaceCompletionHandler_Impl for Activated_Impl {
    fn ActivateCompleted(
        &self,
        _operation: Ref<IActivateAudioInterfaceAsyncOperation>,
    ) -> windows::core::Result<()> {
        if let Ok(mut done) = self.done.lock() {
            if let Some(tx) = done.take() {
                let _ = tx.try_send(());
            }
        }
        Ok(())
    }
}

/// An IAudioClient on process loopback, excluding `exclude_pid`'s process tree.
pub fn activate_process_loopback(exclude_pid: u32) -> Result<IAudioClient> {
    let params = AUDIOCLIENT_ACTIVATION_PARAMS {
        ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
        Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
            ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                TargetProcessId: exclude_pid,
                ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE,
            },
        },
    };
    // A VT_BLOB PROPVARIANT pointing at `params`, which outlives the call. Not cleared: it owns
    // nothing.
    let variant = PROPVARIANT {
        Anonymous: PROPVARIANT_0 {
            Anonymous: std::mem::ManuallyDrop::new(PROPVARIANT_0_0 {
                vt: VT_BLOB,
                wReserved1: 0,
                wReserved2: 0,
                wReserved3: 0,
                Anonymous: PROPVARIANT_0_0_0 {
                    blob: BLOB {
                        cbSize: std::mem::size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>() as u32,
                        pBlobData: &params as *const _ as *mut u8,
                    },
                },
            }),
        },
    };
    let (tx, rx) = sync_channel(1);
    let handler: IActivateAudioInterfaceCompletionHandler = Activated {
        done: Mutex::new(Some(tx)),
    }
    .into();
    // SAFETY: the device path is a static wide string; `variant` and the `params` its blob
    // points at outlive the call (ActivateAudioInterfaceAsync reads the parameters before it
    // returns; the completion only hands back the interface).
    let operation = unsafe {
        ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            &IAudioClient::IID,
            Some(&variant),
            &handler,
        )
    }
    .map_err(|e| anyhow!("process loopback is not available: {e}"))?;
    rx.recv_timeout(ACTIVATION_TIMEOUT)
        .map_err(|_| anyhow!("process loopback did not answer within {ACTIVATION_TIMEOUT:?}"))?;
    let mut result = HRESULT(0);
    let mut unknown = None;
    // SAFETY: activation completed; both out-parameters are valid.
    unsafe { operation.GetActivateResult(&mut result, &mut unknown) }
        .map_err(|e| anyhow!("process loopback: {e}"))?;
    result
        .ok()
        .map_err(|e| anyhow!("process loopback is not available: {e}"))?;
    let unknown = unknown.ok_or_else(|| anyhow!("process loopback gave no interface"))?;
    unknown
        .cast::<IAudioClient>()
        .map_err(|e| anyhow!("process loopback gave no audio client: {e}"))
}

/// Whether process loopback opens here (for `doctor`): activated, initialised and started, then
/// stopped at once (nothing is read or played). Err says why not.
pub fn probe_process_loopback() -> Result<()> {
    let _com = Com::init()?;
    let stream = Stream::open_process_loopback(std::process::id())?;
    drop(stream);
    Ok(())
}
