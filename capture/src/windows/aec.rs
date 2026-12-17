//! The pure parts of Windows' echo cancellation (`voice.rs`), tested on every OS: the Voice
//! Capture DSP's identifiers, how it is told which microphone and which speakers to use, and
//! the 16-bit PCM it hands back.
//!
//! The DSP (`CLSID_CWMAudioAEC`, wmcodecdsp.h) names devices by their position in
//! `IMMDeviceEnumerator::EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE)`, one list per direction,
//! and takes both in one VT_I4 (`MFPKEY_WMAAECMA_DEVICE_INDEXES`): the render (speaker) index in
//! the high 16 bits, the capture (microphone) index in the low 16 bits; -1 is "the default".

/// The rate the DSP runs at in source mode: it outputs at most 16 kHz mono. The recorder
/// resamples it to the file's 48 kHz, so the WAV contract does not change.
pub const AEC_RATE: u32 = 16_000;

/// `CLSID_CWMAudioAEC`, the Voice Capture DSP.
pub const CLSID_CWMAUDIOAEC: u128 = 0x745057c7_f353_4f2d_a7ee_58434477730e;

/// The property set every `MFPKEY_WMAAECMA_*` key shares.
pub const WMAAECMA_FMTID: u128 = 0x6f52c567_0360_4bd2_9617_ccbf1421c939;
/// `MFPKEY_WMAAECMA_SYSTEM_MODE` (VT_I4, an AEC_SYSTEM_MODE).
pub const PID_SYSTEM_MODE: u32 = 2;
/// `MFPKEY_WMAAECMA_DMO_SOURCE_MODE` (VT_BOOL; true: the DSP opens the devices itself).
pub const PID_DMO_SOURCE_MODE: u32 = 3;
/// `MFPKEY_WMAAECMA_DEVICE_INDEXES` (VT_I4, `pack_device_indexes`).
pub const PID_DEVICE_INDEXES: u32 = 4;
/// `MFPKEY_WMAAECMA_FEATURE_MODE` (VT_BOOL; true lets the FEATR_* keys below apply).
pub const PID_FEATURE_MODE: u32 = 5;
/// `MFPKEY_WMAAECMA_FEATR_NS` (VT_I4: 0 off, 1 on).
pub const PID_FEATR_NS: u32 = 8;
/// `MFPKEY_WMAAECMA_FEATR_AGC` (VT_BOOL).
pub const PID_FEATR_AGC: u32 = 9;

/// `SINGLE_CHANNEL_AEC`: one microphone, echo cancellation (AEC_SYSTEM_MODE 0).
pub const SINGLE_CHANNEL_AEC: i32 = 0;

/// `WMAAECMA_E_NO_ACTIVE_RENDER_STREAM`: nothing plays on the speakers the DSP listens to, so
/// it has no echo reference and gives no audio.
pub const E_NO_ACTIVE_RENDER_STREAM: i32 = 0x87CC_000Au32 as i32;

/// DirectShow's `MEDIATYPE_Audio`, `MEDIASUBTYPE_PCM` and `FORMAT_WaveFormatEx`, for the
/// DSP's output type. GUIDs are kept as u128 here (`GUID::from_u128` in voice.rs): the
/// `windows` crates only build for Windows.
pub const MEDIATYPE_AUDIO: u128 = 0x73647561_0000_0010_8000_00aa00389b71;
pub const MEDIASUBTYPE_PCM: u128 = 0x00000001_0000_0010_8000_00aa00389b71;
pub const FORMAT_WAVEFORMATEX: u128 = 0x05589f81_c356_11ce_bf01_00aa0055595a;

/// "Use the default device" in `pack_device_indexes`.
pub const DEFAULT_DEVICE: i32 = -1;

/// `MFPKEY_WMAAECMA_DEVICE_INDEXES`: render index high, capture index low, each 16 bits (so -1
/// is 0xFFFF in its half).
pub fn pack_device_indexes(capture: i32, render: i32) -> i32 {
    (((render as u32) & 0xFFFF) << 16 | ((capture as u32) & 0xFFFF)) as i32
}

/// The DSP's index for the endpoint `id`: its position in the active endpoints of its
/// direction, as `EnumAudioEndpoints` lists them. `ids` holds every item of that collection in
/// order, None where an item's id could not be read (it still takes a position). None when
/// `id` is not there, or past what 16 bits can say.
pub fn device_index(ids: &[Option<String>], id: &str) -> Option<i32> {
    let i = ids.iter().position(|x| x.as_deref() == Some(id))?;
    i32::try_from(i).ok().filter(|i| *i < 0xFFFF)
}

/// Little-endian 16-bit mono PCM as f32 (a trailing odd byte is ignored).
pub fn s16_to_f32(bytes: &[u8]) -> Vec<f32> {
    let (pairs, _) = bytes.as_chunks::<2>();
    pairs
        .iter()
        .map(|b| f32::from(i16::from_le_bytes(*b)) / 32768.0)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn device_indexes_put_the_speakers_high_and_the_microphone_low() {
        assert_eq!(pack_device_indexes(0, 0), 0);
        assert_eq!(pack_device_indexes(2, 1) as u32, 0x0001_0002);
        assert_eq!(pack_device_indexes(3, 0) as u32, 0x0000_0003);
        assert_eq!(pack_device_indexes(0, 5) as u32, 0x0005_0000);
        // -1, "the default", stays -1 within its own half.
        assert_eq!(pack_device_indexes(2, DEFAULT_DEVICE) as u32, 0xFFFF_0002);
        assert_eq!(pack_device_indexes(DEFAULT_DEVICE, 1) as u32, 0x0001_FFFF);
        assert_eq!(pack_device_indexes(DEFAULT_DEVICE, DEFAULT_DEVICE), -1);
    }

    #[test]
    fn the_index_is_the_position_in_the_enumeration_unreadable_items_included() {
        let ids = vec![
            Some("{0.0.1.00000000}.{a}".to_string()),
            None,
            Some("{0.0.1.00000000}.{c}".to_string()),
        ];
        assert_eq!(device_index(&ids, "{0.0.1.00000000}.{a}"), Some(0));
        assert_eq!(device_index(&ids, "{0.0.1.00000000}.{c}"), Some(2));
        assert_eq!(device_index(&ids, "{0.0.1.00000000}.{b}"), None);
        assert_eq!(device_index(&[], "x"), None);
    }

    #[test]
    fn pcm16_becomes_float() {
        let bytes = [0x00, 0x00, 0xFF, 0x7F, 0x00, 0x80, 0x00, 0x40, 0x01];
        assert_eq!(s16_to_f32(&bytes), vec![0.0, 32767.0 / 32768.0, -1.0, 0.5]);
    }

    #[test]
    fn the_identifiers_are_the_sdks() {
        // KSDATAFORMAT_SUBTYPE_PCM's tail: the audio GUIDs are FOURCC-0000-0010-8000-00AA00389B71.
        assert_eq!(MEDIASUBTYPE_PCM >> 96, 1);
        assert_eq!(
            MEDIATYPE_AUDIO >> 96,
            u128::from(u32::from_le_bytes(*b"auds"))
        );
        assert_eq!(
            MEDIATYPE_AUDIO & ((1 << 96) - 1),
            MEDIASUBTYPE_PCM & ((1 << 96) - 1)
        );
        assert_eq!(E_NO_ACTIVE_RENDER_STREAM as u32, 0x87CC_000A);
        assert_eq!(AEC_RATE, 16_000);
    }
}
