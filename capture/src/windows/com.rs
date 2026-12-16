//! COM, strings, the clock and the registry: the small Win32 helpers the rest uses.

use anyhow::{anyhow, Result};
use std::ffi::c_void;
use windows::core::{HSTRING, PWSTR};
use windows::Win32::Devices::FunctionDiscovery::PKEY_Device_FriendlyName;
use windows::Win32::Foundation::{ERROR_SUCCESS, RPC_E_CHANGED_MODE};
use windows::Win32::Media::Audio::{IMMDevice, IMMDeviceEnumerator, MMDeviceEnumerator};
use windows::Win32::System::Com::StructuredStorage::{PropVariantClear, PropVariantToStringAlloc};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
    COINIT_MULTITHREADED, STGM_READ,
};
use windows::Win32::System::Performance::{QueryPerformanceCounter, QueryPerformanceFrequency};
use windows::Win32::System::Registry::{RegGetValueW, HKEY, RRF_RT_REG_DWORD, RRF_RT_REG_SZ};

/// COM for this thread (the multithreaded apartment). Keep it alive longer than every COM
/// object the thread makes: declare it first.
pub struct Com {
    owned: bool,
}

impl Com {
    pub fn init() -> Result<Self> {
        // SAFETY: plain call; paired with CoUninitialize in drop when it succeeded.
        let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        if hr == RPC_E_CHANGED_MODE {
            // The thread already has a single-threaded apartment: use it as it is.
            return Ok(Self { owned: false });
        }
        hr.ok().map_err(|e| anyhow!("cannot start COM: {e}"))?;
        Ok(Self { owned: true })
    }
}

impl Drop for Com {
    fn drop(&mut self) {
        if self.owned {
            // SAFETY: this thread's CoInitializeEx succeeded.
            unsafe { CoUninitialize() };
        }
    }
}

pub fn enumerator() -> Result<IMMDeviceEnumerator> {
    // SAFETY: COM is initialised on this thread (callers hold a `Com`).
    unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
        .map_err(|e| anyhow!("cannot list audio endpoints: {e}"))
}

/// A string COM allocated (an endpoint id), copied and freed.
///
/// # Safety
/// `p` is null or a NUL-terminated string from CoTaskMemAlloc that nothing else frees.
pub unsafe fn take_pwstr(p: PWSTR) -> String {
    if p.is_null() {
        return String::new();
    }
    let s = unsafe { p.to_string() }.unwrap_or_default();
    unsafe { CoTaskMemFree(Some(p.0 as *const c_void)) };
    s
}

pub fn endpoint_id(device: &IMMDevice) -> Result<String> {
    // SAFETY: GetId returns a CoTaskMemAlloc'd string that we own.
    unsafe { Ok(take_pwstr(device.GetId()?)) }
}

/// The endpoint's FriendlyName ("Microphone (Realtek(R) Audio)").
pub fn friendly_name(device: &IMMDevice) -> Result<String> {
    // SAFETY: the property store and the PROPVARIANT are used as documented; the variant is
    // cleared and the string freed.
    unsafe {
        let store = device.OpenPropertyStore(STGM_READ)?;
        let mut value = store.GetValue(&PKEY_Device_FriendlyName)?;
        let text = PropVariantToStringAlloc(&value).map(|p| take_pwstr(p));
        let _ = PropVariantClear(&mut value);
        Ok(text?)
    }
}

pub fn device_by_id(enumerator: &IMMDeviceEnumerator, id: &str) -> Result<IMMDevice> {
    // SAFETY: a NUL-terminated wide string that lives across the call.
    unsafe { enumerator.GetDevice(&HSTRING::from(id)) }
        .map_err(|e| anyhow!("no audio endpoint with the id {id:?} ({e})"))
}

/// Now on the QPC clock, in seconds: the clock WASAPI stamps packets with.
pub fn qpc_now() -> f64 {
    let mut count = 0i64;
    // SAFETY: plain out-parameter; cannot fail on Windows XP and later.
    let _ = unsafe { QueryPerformanceCounter(&mut count) };
    count as f64 / qpc_frequency()
}

fn qpc_frequency() -> f64 {
    use std::sync::OnceLock;
    static FREQ: OnceLock<f64> = OnceLock::new();
    *FREQ.get_or_init(|| {
        let mut f = 0i64;
        // SAFETY: as above.
        let _ = unsafe { QueryPerformanceFrequency(&mut f) };
        if f > 0 {
            f as f64
        } else {
            10_000_000.0
        }
    })
}

/// A packet's `pu64QPCPosition` (100-ns units) in seconds on the same clock as `qpc_now`.
pub fn qpc_position_secs(position: u64) -> Option<f64> {
    (position > 0).then(|| position as f64 / 10_000_000.0)
}

/// A REG_SZ value, None when it is missing or not a string.
pub fn reg_string(root: HKEY, subkey: &str, value: &str) -> Option<String> {
    let mut buf = vec![0u16; 512];
    let mut bytes = (buf.len() * 2) as u32;
    // SAFETY: the buffer holds `bytes` bytes; the names are NUL-terminated wide strings.
    let rc = unsafe {
        RegGetValueW(
            root,
            &HSTRING::from(subkey),
            &HSTRING::from(value),
            RRF_RT_REG_SZ,
            None,
            Some(buf.as_mut_ptr().cast()),
            Some(&mut bytes),
        )
    };
    if rc != ERROR_SUCCESS {
        return None;
    }
    let len = (bytes as usize / 2).min(buf.len());
    let end = buf[..len].iter().position(|c| *c == 0).unwrap_or(len);
    Some(String::from_utf16_lossy(&buf[..end]))
}

/// A REG_DWORD value.
pub fn reg_dword(root: HKEY, subkey: &str, value: &str) -> Option<u32> {
    let mut v = 0u32;
    let mut bytes = 4u32;
    // SAFETY: a 4-byte out buffer; NUL-terminated wide names.
    let rc = unsafe {
        RegGetValueW(
            root,
            &HSTRING::from(subkey),
            &HSTRING::from(value),
            RRF_RT_REG_DWORD,
            None,
            Some((&mut v as *mut u32).cast()),
            Some(&mut bytes),
        )
    };
    (rc == ERROR_SUCCESS).then_some(v)
}

/// `true` when `e` is the error a device that went away gives.
pub fn is_invalidated(e: &windows::core::Error) -> bool {
    e.code() == windows::Win32::Media::Audio::AUDCLNT_E_DEVICE_INVALIDATED
}
