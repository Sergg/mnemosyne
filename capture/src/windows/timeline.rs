//! Keeping the system audio's file as long as the recording. WASAPI loopback hands over no
//! packets while nothing plays, and none while its device is being opened again (the default
//! output changed), whereas the Mac's tap keeps delivering zeros. The live transcript, the
//! level meters and capture health expect a file that grows in real time ("silence still grows
//! the file"), and the two sources of a meeting must line up, so the gaps are filled with
//! silence here.
//!
//! Silence goes in only where the source was quiet: after a stretch with no packets (`idle`,
//! up to `MARGIN` behind now, so a late packet still fits after it) and before a packet that
//! follows a hole in the source's own timestamps (`packet`). While audio flows nothing is
//! inserted, so the small drift between the device's clock and the system's never puts a
//! click into the sound; it is caught up in the next quiet stretch instead. Pure: times are
//! seconds on one clock (QPC on Windows), so it is tested on every OS.

/// A hole in the packets' timestamps shorter than this is jitter, not a gap.
pub const TOLERANCE: f64 = 0.03;
/// Silence for a quiet stretch stays this far behind now.
pub const MARGIN: f64 = 0.15;
/// Idle silence is handed over in pieces of at least this long.
pub const MIN_FILL: f64 = 0.01;

#[derive(Debug, Clone)]
pub struct Timeline {
    /// When the recording began.
    origin: f64,
    /// Seconds written at earlier rates.
    base: f64,
    /// Frames written at the current rate.
    frames: u64,
    rate: u32,
    /// Where the last packet ended, in source time.
    last_end: Option<f64>,
}

impl Timeline {
    pub fn new(origin: f64, rate: u32) -> Self {
        Self {
            origin,
            base: 0.0,
            frames: 0,
            rate: rate.max(1),
            last_end: None,
        }
    }

    pub fn rate(&self) -> u32 {
        self.rate
    }

    /// Seconds of audio handed over so far.
    pub fn covered(&self) -> f64 {
        self.base + self.frames as f64 / f64::from(self.rate)
    }

    /// The source now runs at `rate` (another device was opened).
    pub fn set_rate(&mut self, rate: u32) {
        if rate != self.rate && rate > 0 {
            self.base = self.covered();
            self.frames = 0;
            self.rate = rate;
        }
    }

    /// A stream was opened again: whatever comes next follows a gap.
    pub fn reopened(&mut self) {
        self.last_end = None;
    }

    /// A packet of `frames` frames that started at `at` (None: no timestamp). Returns how many
    /// frames of silence go before it.
    pub fn packet(&mut self, at: Option<f64>, frames: u32, discontinuity: bool) -> u64 {
        let mut gap = 0u64;
        if let Some(at) = at {
            let after_hole = match self.last_end {
                None => true,
                Some(end) => at - end > TOLERANCE,
            };
            if after_hole || discontinuity {
                let missing = (at - self.origin) - self.covered();
                if missing > TOLERANCE {
                    gap = (missing * f64::from(self.rate)).round() as u64;
                }
            }
            self.last_end = Some(at + f64::from(frames) / f64::from(self.rate));
        }
        self.frames += gap + u64::from(frames);
        gap
    }

    /// Nothing arrived by `now`. Returns how many frames of silence to hand over (0 while the
    /// source has delivered within `MARGIN`).
    pub fn idle(&mut self, now: f64) -> u64 {
        if let Some(end) = self.last_end {
            if now - end < MARGIN {
                return 0;
            }
        }
        let missing = (now - MARGIN - self.origin) - self.covered();
        if missing < MIN_FILL {
            return 0;
        }
        let n = (missing * f64::from(self.rate)).floor() as u64;
        self.frames += n;
        n
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const R: u32 = 48_000;

    #[test]
    fn nothing_playing_still_grows_in_real_time() {
        let mut t = Timeline::new(100.0, R);
        assert_eq!(t.idle(100.1), 0); // not past the margin yet
        let mut total = 0;
        let mut now = 100.0;
        for _ in 0..1000 {
            now += 0.01;
            total += t.idle(now);
        }
        // Ten seconds in, the file is ten seconds less the margin long.
        let secs = total as f64 / f64::from(R);
        assert!((secs - (10.0 - MARGIN)).abs() < 0.011, "{secs}");
        assert!((t.covered() - secs).abs() < 1e-9);
    }

    #[test]
    fn steady_packets_get_no_silence_even_with_drift() {
        let mut t = Timeline::new(0.0, R);
        // 10 ms packets whose timestamps run 0.1 % fast: after 60 s the device is 60 ms
        // ahead of what was written, but nothing is ever inserted in the middle of sound.
        let mut at = 0.0;
        for _ in 0..6000 {
            assert_eq!(t.packet(Some(at), 480, false), 0);
            at += 0.01 * 1.001;
            assert_eq!(t.idle(at), 0);
        }
        assert!((t.covered() - 60.0).abs() < 1e-6);
        // The next quiet stretch catches the drift up.
        let gap = t.packet(Some(at + 1.0), 480, false);
        let gap_secs = gap as f64 / f64::from(R);
        assert!((gap_secs - (at + 1.0 - 60.0)).abs() < 0.001, "{gap_secs}");
    }

    #[test]
    fn a_packet_after_a_quiet_stretch_lands_at_its_time() {
        let mut t = Timeline::new(0.0, R);
        assert_eq!(t.packet(Some(0.0), 480, false), 0);
        // Two seconds with no packets, idle polls every 10 ms.
        let mut now = 0.01;
        let mut silence = 0;
        while now < 2.0 {
            silence += t.idle(now);
            now += 0.01;
        }
        let gap = t.packet(Some(2.0), 480, false);
        // The first packet, the silence and the gap end exactly where the second packet
        // starts, two seconds in.
        assert_eq!(
            480 + silence + gap,
            2 * u64::from(R),
            "silence {silence} gap {gap}"
        );
        assert!((t.covered() - 2.01).abs() < 1e-9);
    }

    #[test]
    fn a_late_packet_is_appended_not_dropped() {
        let mut t = Timeline::new(0.0, R);
        t.idle(1.0); // silence to 0.85
                     // A packet stamped before what was already written: it goes after it.
        assert_eq!(t.packet(Some(0.8), 480, false), 0);
        assert!((t.covered() - 0.86).abs() < 1e-9);
    }

    #[test]
    fn jitter_is_not_a_gap() {
        let mut t = Timeline::new(0.0, R);
        assert_eq!(t.packet(Some(0.0), 480, false), 0);
        assert_eq!(t.packet(Some(0.025), 480, false), 0);
        // A discontinuity flag asks for a check, but nothing is missing.
        assert_eq!(t.packet(Some(0.02), 480, true), 0);
    }

    #[test]
    fn a_device_switch_keeps_the_time_across_rates() {
        let mut t = Timeline::new(0.0, R);
        assert_eq!(t.packet(Some(0.0), 48_000, false), 0); // one second at 48 kHz
        t.reopened();
        t.set_rate(44_100);
        // The new device's first packet comes 1.5 s in: half a second of silence at 44.1 kHz.
        assert_eq!(t.packet(Some(1.5), 441, false), 22_050);
        assert!((t.covered() - 1.51).abs() < 1e-9);
        assert_eq!(t.rate(), 44_100);
    }

    #[test]
    fn packets_without_a_time_are_just_counted() {
        let mut t = Timeline::new(0.0, R);
        assert_eq!(t.packet(None, 480, false), 0);
        assert_eq!(t.packet(None, 480, true), 0);
        assert!((t.covered() - 0.02).abs() < 1e-9);
    }
}
