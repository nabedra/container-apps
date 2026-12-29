//! Requests as many visitors make them: each one by itself, at an even rate over time. When the next
//! one comes, which version gets it and whether it breaks is chance, and repeats with the seed.

/// SplitMix64's step from one number to the next.
pub fn mixed(from: u64) -> u64 {
    let z = from.wrapping_add(0x9e37_79b9_7f4a_7c15);
    let z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    let z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    z ^ (z >> 31)
}

pub struct Requests {
    /// xoshiro256++.
    state: [u64; 4],
    /// Seconds since the start.
    at: f64,
}

impl Requests {
    pub fn new(seed: u64) -> Self {
        let mut from = seed;
        let state = std::array::from_fn(|_| {
            let next = mixed(from);
            from = from.wrapping_add(0x9e37_79b9_7f4a_7c15);
            next
        });
        Requests { state, at: 0.0 }
    }

    fn next(&mut self) -> u64 {
        let s = &mut self.state;
        let out = s[0].wrapping_add(s[3]).rotate_left(23).wrapping_add(s[0]);
        let t = s[1] << 17;
        s[2] ^= s[0];
        s[3] ^= s[1];
        s[1] ^= s[2];
        s[0] ^= s[3];
        s[2] ^= t;
        s[3] = s[3].rotate_left(45);
        out
    }

    /// From 0 up to 1, without 1.
    pub fn uniform(&mut self) -> f64 {
        (self.next() >> 11) as f64 / (1_u64 << 53) as f64
    }

    pub fn one_in(&mut self, part: f64) -> bool {
        self.uniform() < part
    }

    /// The time of the next request, with `rate` of them a second.
    pub fn wait(&mut self, rate: f64) -> f64 {
        self.at -= (1.0 - self.uniform()).ln() / rate;
        self.at
    }

    /// The same, or nothing if none comes before `end`. The time is `end` then.
    pub fn wait_until(&mut self, rate: f64, end: f64) -> Option<f64> {
        let at = self.wait(rate);
        self.at = at.min(end);
        (at < end).then_some(at)
    }
}
