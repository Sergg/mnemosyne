//! WASAPI sample formats: what a `WAVEFORMATEX` (or `WAVEFORMATEXTENSIBLE`) says, and its bytes
//! as interleaved f32. Pure, so it is tested on every OS.

/// One sample's encoding in a WASAPI buffer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Sample {
    /// 8-bit unsigned PCM.
    U8,
    I16,
    /// 24-bit PCM packed in 3 bytes.
    I24,
    /// 32-bit PCM container (24 valid bits left-justified count the same).
    I32,
    F32,
    F64,
}

impl Sample {
    pub fn bytes(self) -> usize {
        match self {
            Sample::U8 => 1,
            Sample::I16 => 2,
            Sample::I24 => 3,
            Sample::I32 | Sample::F32 => 4,
            Sample::F64 => 8,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Sample::U8 => "u8",
            Sample::I16 => "s16",
            Sample::I24 => "s24",
            Sample::I32 => "s32",
            Sample::F32 => "float32",
            Sample::F64 => "float64",
        }
    }
}

/// `WAVE_FORMAT_PCM`, `WAVE_FORMAT_IEEE_FLOAT`, `WAVE_FORMAT_EXTENSIBLE`.
pub const TAG_PCM: u16 = 1;
pub const TAG_FLOAT: u16 = 3;
pub const TAG_EXTENSIBLE: u16 = 0xFFFE;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Format {
    pub rate: u32,
    pub channels: u16,
    pub sample: Sample,
    /// Bytes per frame (all channels).
    pub block_align: usize,
}

impl Format {
    /// From a format's fields. `sub_tag` is an extensible format's SubFormat GUID's first field
    /// (KSDATAFORMAT_SUBTYPE_PCM is 1, _IEEE_FLOAT 3, as the plain tags), None for a plain one.
    pub fn describe(
        tag: u16,
        sub_tag: Option<u32>,
        bits: u16,
        channels: u16,
        rate: u32,
        block_align: u16,
    ) -> Result<Format, String> {
        let kind = if tag == TAG_EXTENSIBLE {
            match sub_tag {
                Some(t) if t <= u32::from(u16::MAX) => t as u16,
                _ => return Err(format!("an extensible format with sub-format {sub_tag:?}")),
            }
        } else {
            tag
        };
        let sample = match (kind, bits) {
            (TAG_PCM, 8) => Sample::U8,
            (TAG_PCM, 16) => Sample::I16,
            (TAG_PCM, 24) => Sample::I24,
            (TAG_PCM, 32) => Sample::I32,
            (TAG_FLOAT, 32) => Sample::F32,
            (TAG_FLOAT, 64) => Sample::F64,
            _ => {
                return Err(format!(
                    "format tag {kind} with {bits} bits is not supported"
                ))
            }
        };
        if channels == 0 || rate == 0 {
            return Err(format!("{rate} Hz with {channels} channels"));
        }
        let block_align = usize::from(block_align);
        if block_align < sample.bytes() * usize::from(channels) {
            return Err(format!(
                "block align {block_align} is too small for {channels} x {}",
                sample.label()
            ));
        }
        Ok(Format {
            rate,
            channels,
            sample,
            block_align,
        })
    }

    /// "48000 Hz, 2 ch, float32".
    pub fn text(&self) -> String {
        format!(
            "{} Hz, {} ch, {}",
            self.rate,
            self.channels,
            self.sample.label()
        )
    }

    /// `frames` frames of a buffer as interleaved f32 in [-1, 1].
    pub fn to_f32(&self, bytes: &[u8], frames: usize) -> Vec<f32> {
        let ch = usize::from(self.channels);
        let size = self.sample.bytes();
        // A wider block (padding after the samples) is skipped frame by frame.
        let frames = frames.min(bytes.len() / self.block_align);
        let mut out = Vec::with_capacity(frames * ch);
        for f in 0..frames {
            let frame = &bytes[f * self.block_align..];
            for c in 0..ch {
                let b = &frame[c * size..c * size + size];
                out.push(match self.sample {
                    Sample::U8 => (f32::from(b[0]) - 128.0) / 128.0,
                    Sample::I16 => f32::from(i16::from_le_bytes([b[0], b[1]])) / 32_768.0,
                    Sample::I24 => {
                        // Sign-extend through the top byte of an i32.
                        let v = i32::from_le_bytes([0, b[0], b[1], b[2]]) >> 8;
                        v as f32 / 8_388_608.0
                    }
                    Sample::I32 => {
                        i32::from_le_bytes([b[0], b[1], b[2], b[3]]) as f32 / 2_147_483_648.0
                    }
                    Sample::F32 => f32::from_le_bytes([b[0], b[1], b[2], b[3]]),
                    Sample::F64 => {
                        f64::from_le_bytes([b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]]) as f32
                    }
                });
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plain_and_extensible_formats_are_read() {
        let f = Format::describe(TAG_EXTENSIBLE, Some(3), 32, 2, 48000, 8).unwrap();
        assert_eq!(f.sample, Sample::F32);
        assert_eq!(f.text(), "48000 Hz, 2 ch, float32");
        let f = Format::describe(TAG_PCM, None, 16, 1, 16000, 2).unwrap();
        assert_eq!(f.sample, Sample::I16);
        let f = Format::describe(TAG_EXTENSIBLE, Some(1), 24, 2, 44100, 6).unwrap();
        assert_eq!(f.sample, Sample::I24);
        assert!(Format::describe(TAG_EXTENSIBLE, None, 32, 2, 48000, 8).is_err());
        assert!(Format::describe(0x0055, None, 16, 2, 48000, 4).is_err()); // MP3
        assert!(Format::describe(TAG_PCM, None, 16, 2, 48000, 2).is_err()); // block too small
        assert!(Format::describe(TAG_PCM, None, 16, 0, 48000, 2).is_err());
    }

    #[test]
    fn samples_become_f32() {
        let f = Format::describe(TAG_PCM, None, 16, 2, 48000, 4).unwrap();
        let bytes: Vec<u8> = [i16::MIN, i16::MAX, 0, 16384]
            .iter()
            .flat_map(|s| s.to_le_bytes())
            .collect();
        assert_eq!(f.to_f32(&bytes, 2), vec![-1.0, 32767.0 / 32768.0, 0.0, 0.5]);

        let f = Format::describe(TAG_PCM, None, 24, 1, 48000, 3).unwrap();
        // -8388608 (min), 4194304 (half), -1
        let bytes = [0x00, 0x00, 0x80, 0x00, 0x00, 0x40, 0xFF, 0xFF, 0xFF];
        let got = f.to_f32(&bytes, 3);
        assert_eq!(got[0], -1.0);
        assert_eq!(got[1], 0.5);
        assert!((got[2] + 1.0 / 8_388_608.0).abs() < 1e-12);

        let f = Format::describe(TAG_FLOAT, None, 32, 1, 48000, 4).unwrap();
        let bytes: Vec<u8> = [0.25f32, -0.75]
            .iter()
            .flat_map(|s| s.to_le_bytes())
            .collect();
        assert_eq!(f.to_f32(&bytes, 2), vec![0.25, -0.75]);

        let f = Format::describe(TAG_PCM, None, 8, 1, 8000, 1).unwrap();
        assert_eq!(f.to_f32(&[0, 128, 192], 3), vec![-1.0, 0.0, 0.5]);

        let f = Format::describe(TAG_EXTENSIBLE, Some(1), 32, 1, 48000, 4).unwrap();
        assert_eq!(f.to_f32(&i32::MIN.to_le_bytes(), 1), vec![-1.0]);
    }

    #[test]
    fn a_short_buffer_gives_only_whole_frames() {
        let f = Format::describe(TAG_PCM, None, 16, 2, 48000, 4).unwrap();
        assert_eq!(f.to_f32(&[0u8; 10], 5).len(), 4);
    }
}
