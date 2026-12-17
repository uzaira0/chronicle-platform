//! capacity-probe: measurements the model's coefficients come from, run on the benchmark image.
//! Rust because the server-side encoder, the preprocessing worker and the exporter are planned in Rust (PROPOSAL 5.1,
//! D4); timing the Python bindings would measure the wrong program.
//!
//!   capacity-probe codec --raw FILE.f32 --decim K --n N --values V [--reps R]
//!       pcodec encode/decode of bursts cut from a (rows, 3) float32 file; offsets as the run driver makes them
//!       (nominal period + normal(0, 300 us) jitter). Prints JSON: bytes per burst, ns per value encode/decode.
//!   capacity-probe deflate --raw FILE.f32 [--mb M]
//!       DEFLATE level 6 compress and inflate throughput on packed float32 + varint deltas (the upload body).
//!   capacity-probe export --pass-file F --port P --sql SQL [--csv]
//!       runs SQL returning (stream_id int8, burst_start timestamptz, payload bytea) in order, decodes every payload,
//!       optionally formats today's CSV row per reading (sample_id name-based UUID, time, values); prints JSON timings.
//!   capacity-probe sha256 --file F    (not used: sha256 throughput is measured with sha256sum in the container)

use std::io::Write;
use std::time::Instant;

fn arg(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1).cloned())
}

fn read_f32(path: &str) -> Vec<f32> {
    let b = std::fs::read(path).expect("raw file");
    b.chunks_exact(4).map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]])).collect()
}

/// Deterministic jitter (xorshift + Box-Muller), so runs repeat.
struct Rng(u64);
impl Rng {
    fn next(&mut self) -> f64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 >> 11) as f64 / (1u64 << 53) as f64
    }
    fn normal(&mut self) -> f64 {
        let (u, v) = (self.next().max(1e-12), self.next());
        (-2.0 * u.ln()).sqrt() * (2.0 * std::f64::consts::PI * v).cos()
    }
}

fn encode(values: &[Vec<f32>], off: &[i64]) -> Vec<u8> {
    let cfg = pco::ChunkConfig::default();
    let mut out = vec![3u8, 0u8];
    out.extend_from_slice(&(off.len() as u16).to_le_bytes());
    for v in values {
        let c = pco::standalone::simple_compress(v, &cfg).expect("pco");
        out.extend_from_slice(&(c.len() as u32).to_le_bytes());
        out.extend_from_slice(&c);
    }
    let c = pco::standalone::simple_compress(off, &cfg).expect("pco");
    out.extend_from_slice(&(c.len() as u32).to_le_bytes());
    out.extend_from_slice(&c);
    out
}

/// Offsets from zigzag varints of delta-of-delta (bench_lib.py dod_enc).
fn dod_dec(buf: &[u8]) -> Vec<i64> {
    let (mut out, mut u, mut shift, mut d, mut t) = (Vec::new(), 0u64, 0u32, 0i64, 0i64);
    for &b in buf {
        u |= ((b & 0x7f) as u64) << shift;
        shift += 7;
        if b < 0x80 {
            let dd = (u >> 1) as i64 ^ -((u & 1) as i64);
            d += dd;
            t += d;
            out.push(t);
            u = 0;
            shift = 0;
        }
    }
    out
}

/// Decode a burst payload by its header (codec u8, flags u8, n u16), as capdrive.py make_payload writes it:
/// codec 3 pcodec (length-prefixed pco arrays: `values` float32 arrays, then int64 offsets); codec 4 zstd-19 and
/// codec 1 zstd-3 of the float32 values (codec 1 byte-shuffled) followed by the dod-varint offsets; codec 0 raw.
fn decode(buf: &[u8], values: usize) -> (Vec<Vec<f32>>, Vec<i64>) {
    let n = u16::from_le_bytes([buf[2], buf[3]]) as usize;
    match buf[0] {
        0 | 1 | 4 => {
            let body = if buf[0] == 0 { buf[4..].to_vec() } else { zstd::stream::decode_all(&buf[4..]).expect("zstd decode") };
            let mut vals = Vec::with_capacity(values);
            for k in 0..values {
                let b = &body[k * 4 * n..(k + 1) * 4 * n];
                let v: Vec<f32> = if buf[0] == 1 {
                    (0..n).map(|j| f32::from_le_bytes([b[j], b[n + j], b[2 * n + j], b[3 * n + j]])).collect()
                } else {
                    b.chunks_exact(4).map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]])).collect()
                };
                vals.push(v);
            }
            return (vals, dod_dec(&body[values * 4 * n..]));
        }
        3 => {}
        c => panic!("unknown payload codec {c}"),
    }
    let mut pos = 4;
    let mut vals = Vec::with_capacity(values);
    for _ in 0..values {
        let len = u32::from_le_bytes(buf[pos..pos + 4].try_into().unwrap()) as usize;
        pos += 4;
        vals.push(pco::standalone::simple_decompress::<f32>(&buf[pos..pos + len]).expect("pco decode"));
        pos += len;
    }
    let len = u32::from_le_bytes(buf[pos..pos + 4].try_into().unwrap()) as usize;
    pos += 4;
    let off = pco::standalone::simple_decompress::<i64>(&buf[pos..pos + len]).expect("pco decode");
    (vals, off)
}

fn codec(args: &[String]) {
    let raw = read_f32(&arg(args, "--raw").expect("--raw"));
    let decim: usize = arg(args, "--decim").map(|s| s.parse().unwrap()).unwrap_or(1);
    let n: usize = arg(args, "--n").map(|s| s.parse().unwrap()).unwrap_or(1500);
    let values: usize = arg(args, "--values").map(|s| s.parse().unwrap()).unwrap_or(3);
    let reps: usize = arg(args, "--reps").map(|s| s.parse().unwrap()).unwrap_or(5);
    let hz: f64 = arg(args, "--hz").map(|s| s.parse().unwrap()).unwrap_or(50.0);
    let rows: Vec<[f32; 3]> = raw.chunks_exact(3).step_by(decim).map(|c| [c[0], c[1], c[2]]).collect();
    let max_readings = 600_000usize;
    let mut bursts = Vec::new();
    let mut rng = Rng(20261208);
    let mut i = 0;
    while i + n <= rows.len() && bursts.len() * n < max_readings {
        let vals: Vec<Vec<f32>> = (0..values).map(|k| rows[i..i + n].iter().map(|r| r[k % 3]).collect()).collect();
        let mut off = Vec::with_capacity(n);
        let mut t = 0i64;
        for j in 0..n {
            if j > 0 {
                t += ((1e6 / hz) + rng.normal() * 300.0).round().max(1.0) as i64;
            }
            off.push(t);
        }
        bursts.push((vals, off));
        i += n;
    }
    let mut enc_ns = Vec::new();
    let mut dec_ns = Vec::new();
    let mut bytes = 0usize;
    let mut sizes: Vec<f64> = Vec::new();
    let total_values = (bursts.len() * n * (values + 1)) as f64;
    for _ in 0..reps {
        let t0 = Instant::now();
        let enc: Vec<Vec<u8>> = bursts.iter().map(|(v, o)| encode(v, o)).collect();
        enc_ns.push(t0.elapsed().as_nanos() as f64 / total_values);
        bytes = enc.iter().map(|e| e.len()).sum();
        sizes = enc.iter().map(|e| e.len() as f64).collect();
        let t1 = Instant::now();
        let mut check = 0usize;
        for e in &enc {
            let (v, o) = decode(e, values);
            check += v.len() + o.len();
        }
        dec_ns.push(t1.elapsed().as_nanos() as f64 / total_values);
        assert!(check > 0);
    }
    let mean = sizes.iter().sum::<f64>() / sizes.len().max(1) as f64;
    let bytes_sd = (sizes.iter().map(|x| (x - mean) * (x - mean)).sum::<f64>() / (sizes.len().max(2) - 1) as f64).sqrt();
    let mut sorted = sizes.clone();
    sorted.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let bytes_q: Vec<f64> = chronicle_capacity_model::model::SHAPE_LEVELS
        .iter()
        .map(|u| sorted[((u * sorted.len() as f64) as usize).min(sorted.len() - 1)] / mean)
        .collect();
    enc_ns.sort_by(|a, b| a.partial_cmp(b).unwrap());
    dec_ns.sort_by(|a, b| a.partial_cmp(b).unwrap());
    println!(
        "{}",
        serde_json::json!({
            "probe": "codec", "n": n, "values": values, "hz": hz, "decim": decim, "bursts": bursts.len(),
            "bytes_per_burst": bytes as f64 / bursts.len().max(1) as f64,
            "bytes_sd": bytes_sd,
            "bytes_q": bytes_q,
            "encode_ns_per_value": {"median": enc_ns[enc_ns.len() / 2], "min": enc_ns[0], "max": enc_ns[enc_ns.len() - 1]},
            "decode_ns_per_value": {"median": dec_ns[dec_ns.len() / 2], "min": dec_ns[0], "max": dec_ns[dec_ns.len() - 1]},
            "reps": reps
        })
    );
}

fn deflate(args: &[String]) {
    use flate2::Compression;
    use flate2::read::DeflateDecoder;
    use flate2::write::DeflateEncoder;
    use std::io::Read;
    let raw = read_f32(&arg(args, "--raw").expect("--raw"));
    let mb: usize = arg(args, "--mb").map(|s| s.parse().unwrap()).unwrap_or(64);
    let mut body = Vec::with_capacity(mb << 20);
    let mut rng = Rng(7);
    'outer: loop {
        for c in raw.chunks(1500 * 3) {
            for v in c {
                body.extend_from_slice(&v.to_le_bytes());
            }
            for _ in 0..c.len() / 3 {
                let d = ((rng.normal() * 300.0).round() as i64) << 1;
                let mut u = (d ^ (d >> 63)) as u64 + 40_000;
                loop {
                    let b = (u & 0x7f) as u8;
                    u >>= 7;
                    if u == 0 {
                        body.push(b);
                        break;
                    }
                    body.push(b | 0x80);
                }
            }
            if body.len() >= mb << 20 {
                break 'outer;
            }
        }
    }
    let mut ns_c = Vec::new();
    let mut ns_d = Vec::new();
    let mut clen = 0;
    for _ in 0..5 {
        let t0 = Instant::now();
        let mut e = DeflateEncoder::new(Vec::new(), Compression::new(6));
        e.write_all(&body).unwrap();
        let c = e.finish().unwrap();
        ns_c.push(t0.elapsed().as_nanos() as f64 / body.len() as f64);
        clen = c.len();
        let t1 = Instant::now();
        let mut d = DeflateDecoder::new(&c[..]);
        let mut out = Vec::with_capacity(body.len());
        d.read_to_end(&mut out).unwrap();
        ns_d.push(t1.elapsed().as_nanos() as f64 / clen as f64);
        assert_eq!(out.len(), body.len());
    }
    ns_c.sort_by(|a, b| a.partial_cmp(b).unwrap());
    ns_d.sort_by(|a, b| a.partial_cmp(b).unwrap());
    println!(
        "{}",
        serde_json::json!({"probe": "deflate", "bytes": body.len(), "ratio": clen as f64 / body.len() as f64,
            "compress_ns_per_input_byte": {"median": ns_c[2], "min": ns_c[0], "max": ns_c[4]},
            "inflate_ns_per_compressed_byte": {"median": ns_d[2], "min": ns_d[0], "max": ns_d[4]}})
    );
}

fn export(args: &[String]) {
    let pass = std::fs::read_to_string(arg(args, "--pass-file").expect("--pass-file")).expect("pass file");
    let port: u16 = arg(args, "--port").map(|s| s.parse().unwrap()).unwrap_or(55421);
    let sql = arg(args, "--sql").expect("--sql");
    let csv = args.iter().any(|a| a == "--csv");
    let mut client = postgres::Config::new()
        .host("127.0.0.1")
        .port(port)
        .user("chronicle")
        .password(pass.trim())
        .dbname("chronicle")
        .connect(postgres::NoTls)
        .expect("connect");
    let t0 = Instant::now();
    let rows = client.query(sql.as_str(), &[]).expect("query");
    let t_query = t0.elapsed().as_secs_f64();
    let ns = uuid::Uuid::from_bytes([0x6b, 0xa7, 0xb8, 0x10, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8]);
    let mut readings = 0usize;
    let mut payload_bytes = 0usize;
    let mut csv_bytes = 0usize;
    let mut t_decode = 0.0;
    let mut t_csv = 0.0;
    let mut sink: Vec<u8> = Vec::with_capacity(1 << 20);
    for r in &rows {
        let stream: i64 = r.get(0);
        let start: std::time::SystemTime = r.get(1);
        let values: i16 = r.get(2);
        let payload: &[u8] = r.get(3);
        payload_bytes += payload.len();
        let td = Instant::now();
        let (vals, off) = decode(payload, values as usize);
        t_decode += td.elapsed().as_secs_f64();
        readings += off.len();
        if csv {
            let tc = Instant::now();
            let base_us = start.duration_since(std::time::UNIX_EPOCH).unwrap().as_micros() as i64;
            for (j, o) in off.iter().enumerate() {
                let mut name = [0u8; 28];
                name[..8].copy_from_slice(&stream.to_le_bytes());
                name[8..16].copy_from_slice(&base_us.to_le_bytes());
                name[16..20].copy_from_slice(&(j as u32).to_le_bytes());
                let id = uuid::Uuid::new_v5(&ns, &name);
                let _ = write!(sink, "{},{},{},[", id, stream, base_us + o);
                for (k, v) in vals.iter().enumerate() {
                    if k > 0 {
                        sink.push(b',');
                    }
                    let _ = write!(sink, "{}", v[j]);
                }
                sink.extend_from_slice(b"]\n");
                if sink.len() > (1 << 20) {
                    csv_bytes += sink.len();
                    sink.clear();
                }
            }
            t_csv += tc.elapsed().as_secs_f64();
        }
    }
    csv_bytes += sink.len();
    let total = t0.elapsed().as_secs_f64();
    println!(
        "{}",
        serde_json::json!({"probe": "export", "rows": rows.len(), "readings": readings, "payload_bytes": payload_bytes,
            "csv_bytes": csv_bytes, "query_s": t_query, "decode_s": t_decode, "csv_s": t_csv, "total_s": total})
    );
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str) {
        Some("codec") => codec(&args),
        Some("deflate") => deflate(&args),
        Some("export") => export(&args),
        _ => eprintln!("usage: capacity-probe codec|deflate|export ..."),
    }
}

#[cfg(test)]
mod tests {
    /// The decoder reads every codec capdrive.py writes (fixtures from driver/diag/payload_fixtures.py, which
    /// calls capdrive.make_payload); V7's zstd-19 payloads made the export probe panic before codec dispatch.
    #[test]
    fn decodes_driver_payloads() {
        let fx: serde_json::Value = serde_json::from_str(include_str!("../../data/payload-fixtures.json")).unwrap();
        for f in fx.as_array().unwrap() {
            let hex = f["payload"].as_str().unwrap();
            let buf: Vec<u8> = (0..hex.len()).step_by(2).map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap()).collect();
            let want: Vec<Vec<f32>> = f["values"].as_array().unwrap().iter().map(|v| v.as_array().unwrap().iter().map(|x| x.as_f64().unwrap() as f32).collect()).collect();
            let off: Vec<i64> = f["offsets"].as_array().unwrap().iter().map(|x| x.as_i64().unwrap()).collect();
            let (vals, got_off) = super::decode(&buf, want.len());
            assert_eq!(vals, want, "{} values", f["codec"]);
            assert_eq!(got_off, off, "{} offsets", f["codec"]);
        }
    }
}
