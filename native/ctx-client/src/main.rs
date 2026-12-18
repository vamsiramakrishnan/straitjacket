use std::env;
use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

const MAX_FRAME: usize = 16 * 1024 * 1024;
const HOOK_SOCKET_TIMEOUT_SECS: u64 = 15;
const RUN_SOCKET_TIMEOUT_SECS: u64 = 120;
// `ctx run` defaults: its --timeout, and the slack the reply gets past the
// longest the daemon can take (the window or the command's timeout).
const RUN_DEFAULT_TIMEOUT_SECS: f64 = 600.0;
const RUN_REPLY_MARGIN_SECS: u64 = 60;
const AUTOSTART_TIMEOUT_MS: u64 = 2500;

fn write_json_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write as _;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn find_key_value_pos<'a>(json: &'a str, key: &str) -> Option<&'a str> {
    let bytes = json.as_bytes();
    let mut i = 0;
    let mut in_str = false;
    let mut escaped = false;
    let mut depth = 0usize;

    while i < bytes.len() {
        let b = bytes[i];
        if in_str {
            if escaped {
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                in_str = false;
            }
            i += 1;
            continue;
        }
        match b {
            b'{' | b'[' => {
                depth += 1;
                i += 1;
            }
            b'}' | b']' => {
                depth = depth.saturating_sub(1);
                i += 1;
            }
            b'"' => {
                if depth == 1 {
                    if let Some((parsed_key, rest)) = decode_json_string(&json[i..]) {
                        let rest_trimmed = rest.trim_start();
                        if let Some(after_colon) = rest_trimmed.strip_prefix(':') {
                            if parsed_key == key {
                                return Some(after_colon.trim_start());
                            }
                        }
                    }
                }
                in_str = true;
                i += 1;
            }
            _ => i += 1,
        }
    }
    None
}

fn parse_u16_hex(slice: &str) -> Option<u16> {
    let bytes = slice.as_bytes().get(..4)?;
    let hex = std::str::from_utf8(bytes).ok()?;
    u16::from_str_radix(hex, 16).ok()
}

fn decode_json_string(s: &str) -> Option<(String, &str)> {
    if !s.starts_with('"') {
        return None;
    }
    let mut out = String::new();
    let mut idx = 1;
    let bytes = s.as_bytes();
    while idx < bytes.len() {
        let ch = s[idx..].chars().next()?;
        idx += ch.len_utf8();
        match ch {
            '"' => return Some((out, &s[idx..])),
            '\\' => {
                let esc = s[idx..].chars().next()?;
                idx += esc.len_utf8();
                match esc {
                    '"' => out.push('"'),
                    '\\' => out.push('\\'),
                    '/' => out.push('/'),
                    'b' => out.push('\x08'),
                    'f' => out.push('\x0c'),
                    'n' => out.push('\n'),
                    'r' => out.push('\r'),
                    't' => out.push('\t'),
                    'u' => {
                        let code = parse_u16_hex(&s[idx..])?;
                        idx += 4;
                        if (0xD800..=0xDBFF).contains(&code) && s[idx..].starts_with("\\u") {
                            let low = parse_u16_hex(s.get(idx + 2..)?)?;
                            if (0xDC00..=0xDFFF).contains(&low) {
                                idx += 6;
                                let combined = 0x10000
                                    + (((code as u32 - 0xD800) << 10) | (low as u32 - 0xDC00));
                                out.push(char::from_u32(combined)?);
                                continue;
                            }
                        }
                        if let Some(c) = char::from_u32(code as u32) {
                            out.push(c);
                        }
                    }
                    other => out.push(other),
                }
            }
            c => out.push(c),
        }
    }
    None
}

fn parse_exit_code(resp_json: &str) -> i32 {
    find_key_value_pos(resp_json, "exit_code")
        .and_then(|rest| {
            let end = rest
                .find(|c: char| !c.is_ascii_digit() && c != '-')
                .unwrap_or(rest.len());
            rest[..end].parse::<i32>().ok()
        })
        .unwrap_or(0)
}

fn parse_hook_response(resp_json: &str) -> Option<(i32, String)> {
    let ok_val = find_key_value_pos(resp_json, "ok")?;
    if !ok_val.starts_with("true") {
        return None;
    }
    let exit_code = parse_exit_code(resp_json);
    let stdout_val = find_key_value_pos(resp_json, "stdout")?;
    let (stdout, _) = decode_json_string(stdout_val)?;
    Some((exit_code, stdout))
}

fn parse_run_response(resp_json: &str) -> Option<(i32, String, String)> {
    let ok_val = find_key_value_pos(resp_json, "ok")?;
    if !ok_val.starts_with("true") {
        return None;
    }
    let exit_code = parse_exit_code(resp_json);
    let stdout = find_key_value_pos(resp_json, "stdout")
        .and_then(|v| decode_json_string(v).map(|(s, _)| s))
        .unwrap_or_default();
    let stderr = find_key_value_pos(resp_json, "stderr")
        .and_then(|v| decode_json_string(v).map(|(s, _)| s))
        .unwrap_or_default();
    Some((exit_code, stdout, stderr))
}

fn ctx_cmd_parts() -> Vec<String> {
    if let Ok(bin) = env::var("CTX_DAEMON_BIN") {
        let trimmed = bin.trim();
        if !trimmed.is_empty() {
            return vec![trimmed.to_string()];
        }
    }
    if let Ok(py) = env::var("CTX_PYTHON_BIN") {
        let trimmed = py.trim();
        if !trimmed.is_empty() {
            return vec![trimmed.to_string(), "-P".into(), "-m".into(), "ctx".into()];
        }
    }
    if Command::new("ctx")
        .arg("version")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok()
    {
        return vec!["ctx".into()];
    }
    vec!["python3".into(), "-P".into(), "-m".into(), "ctx".into()]
}

fn spawn_daemon(sock_path: &PathBuf) -> bool {
    let parts = ctx_cmd_parts();
    let Some((prog, prefix_args)) = parts.split_first() else {
        return false;
    };
    let mut cmd = Command::new(prog);
    cmd.args(prefix_args)
        .arg("daemon")
        .arg("serve")
        .arg("--socket")
        .arg(sock_path)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    cmd.spawn().is_ok()
}

fn connect_with_autostart(sock_path: &PathBuf) -> Option<UnixStream> {
    if let Ok(stream) = UnixStream::connect(sock_path) {
        return Some(stream);
    }
    if env::var("CTX_DAEMON_NO_AUTOSTART").as_deref() == Ok("1") {
        return None;
    }
    if !spawn_daemon(sock_path) {
        return None;
    }
    let deadline = Instant::now() + Duration::from_millis(AUTOSTART_TIMEOUT_MS);
    let mut backoff = Duration::from_millis(5);
    while Instant::now() < deadline {
        thread::sleep(backoff);
        if let Ok(stream) = UnixStream::connect(sock_path) {
            return Some(stream);
        }
        backoff = (backoff * 2).min(Duration::from_millis(50));
    }
    None
}

/// What became of one request frame.
enum Reply {
    /// The daemon never took the request: running the command locally is safe.
    NotSent,
    /// The daemon took the request but no whole answer came back (a read
    /// timeout, a closed or broken socket): it may have run the command.
    Lost,
    Answer(String),
}

/// Did the daemon close the connection (end of file, a reset), rather than
/// the read time out?
fn closed(err: &io::Error) -> bool {
    matches!(
        err.kind(),
        io::ErrorKind::UnexpectedEof
            | io::ErrorKind::ConnectionReset
            | io::ErrorKind::ConnectionAborted
            | io::ErrorKind::BrokenPipe
    )
}

/// One response frame. `Err(true)`: the daemon closed the connection before
/// a whole frame came; `Err(false)`: any other failure (a read timeout, a
/// frame that is not text).
fn read_frame(stream: &mut UnixStream) -> Result<String, bool> {
    let mut hdr = [0u8; 4];
    if let Err(err) = stream.read_exact(&mut hdr) {
        return Err(closed(&err));
    }
    let len = u32::from_be_bytes(hdr) as usize;
    if len == 0 || len > MAX_FRAME {
        return Err(false);
    }
    let mut buf = vec![0u8; len];
    if let Err(err) = stream.read_exact(&mut buf) {
        return Err(closed(&err));
    }
    String::from_utf8(buf).map_err(|_| false)
}

fn is_ack(frame: &str) -> bool {
    find_key_value_pos(frame, "accepted").is_some_and(|v| v.starts_with("true"))
}

/// Send one request and read its answer. With `ack` the request asked the
/// daemon to say it took it (`{"accepted":true}`) before it starts a run:
/// a connection closed before that frame means the daemon never took it (a
/// daemon that is stopping closes a queued connection unread), so it is
/// `NotSent`; anything lost after it is `Lost`.
fn send_daemon_frame(sock_path: &PathBuf, body: &str, timeout_secs: u64, ack: bool) -> Reply {
    let body_bytes = body.as_bytes();
    if body_bytes.len() > MAX_FRAME {
        return Reply::NotSent;
    }
    let Some(mut stream) = connect_with_autostart(sock_path) else {
        return Reply::NotSent;
    };
    let timeout = Some(Duration::from_secs(timeout_secs));
    let _ = stream.set_read_timeout(timeout);
    let _ = stream.set_write_timeout(timeout);

    let header = (body_bytes.len() as u32).to_be_bytes();
    if stream.write_all(&header).is_err() || stream.write_all(body_bytes).is_err() {
        // A partial frame is never dispatched by the daemon.
        return Reply::NotSent;
    }
    let _ = stream.flush();

    if ack {
        match read_frame(&mut stream) {
            Err(true) => return Reply::NotSent,
            Err(false) => return Reply::Lost,
            // A daemon that predates the acknowledgement answers at once.
            Ok(text) if !is_ack(&text) => return Reply::Answer(text),
            Ok(_) => {}
        }
    }
    match read_frame(&mut stream) {
        Ok(text) => Reply::Answer(text),
        Err(_) => Reply::Lost,
    }
}

/// The seconds a `ctx run` may take before the daemon answers: its
/// `--bg-after` window when it has one, else its `--timeout` (600 s by
/// default), plus a margin; never less than the old fixed read timeout.
/// Only the options before `--` are read.
fn run_reply_timeout_secs(argv: &[String]) -> u64 {
    let mut timeout = RUN_DEFAULT_TIMEOUT_SECS;
    let mut window: Option<f64> = None;
    let mut i = 1;
    while i < argv.len() {
        let a = argv[i].as_str();
        if a == "--" {
            break;
        }
        let (name, inline) = match a.split_once('=') {
            Some((n, v)) => (n, Some(v.to_string())),
            None => (a, None),
        };
        if name == "--timeout" || name == "--bg-after" {
            let value = match inline {
                Some(v) => Some(v),
                None => {
                    i += 1;
                    argv.get(i).cloned()
                }
            };
            if let Some(v) = value.and_then(|v| v.parse::<f64>().ok()) {
                if v.is_finite() && v >= 0.0 {
                    if name == "--timeout" {
                        timeout = v;
                    } else {
                        window = Some(v);
                    }
                }
            }
        }
        i += 1;
    }
    let bound = window.unwrap_or(timeout).min(86_400.0).ceil() as u64;
    (bound + RUN_REPLY_MARGIN_SECS).max(RUN_SOCKET_TIMEOUT_SECS)
}

fn try_daemon_hook(
    sock_path: &PathBuf,
    flavor: &str,
    stage: &str,
    cwd: &str,
    payload_raw: &str,
) -> Option<(i32, String)> {
    let mut body = String::with_capacity(payload_raw.len() + 128);
    body.push_str("{\"op\":\"hook\",\"flavor\":");
    write_json_str(&mut body, flavor);
    body.push_str(",\"stage\":");
    write_json_str(&mut body, stage);
    body.push_str(",\"cwd\":");
    write_json_str(&mut body, cwd);
    body.push_str(",\"payload_raw\":");
    write_json_str(&mut body, payload_raw);
    body.push('}');

    match send_daemon_frame(sock_path, &body, HOOK_SOCKET_TIMEOUT_SECS, false) {
        Reply::Answer(resp_str) => parse_hook_response(&resp_str),
        // A hook decision is recomputed locally (the fallback), as before.
        Reply::NotSent | Reply::Lost => None,
    }
}

/// What the daemon did with a routed command.
enum RunOutcome {
    Done(i32, String, String),
    /// Not handled: run it locally.
    Fallback,
    /// A `ctx run` the daemon said it took and never answered: it may be
    /// running or have run, so it is not run a second time.
    Lost,
}

fn try_daemon_run(sock_path: &PathBuf, argv: &[String], cwd: &str) -> RunOutcome {
    let is_run = argv.first().map(String::as_str) == Some("run");
    let mut body = String::with_capacity(256);
    body.push_str("{\"op\":\"run\",\"cwd\":");
    write_json_str(&mut body, cwd);
    if is_run {
        // A command must run exactly once: ask the daemon to say it took it.
        body.push_str(",\"ack\":true");
    }
    body.push_str(",\"argv\":[");
    for (idx, arg) in argv.iter().enumerate() {
        if idx > 0 {
            body.push(',');
        }
        write_json_str(&mut body, arg);
    }
    body.push_str("]}");

    let timeout = if is_run {
        run_reply_timeout_secs(argv)
    } else {
        RUN_SOCKET_TIMEOUT_SECS
    };
    match send_daemon_frame(sock_path, &body, timeout, is_run) {
        Reply::Answer(resp_str) => match parse_run_response(&resp_str) {
            Some((code, out, err)) => RunOutcome::Done(code, out, err),
            None => RunOutcome::Fallback,
        },
        Reply::NotSent => RunOutcome::Fallback,
        // Reading verbs are safe to repeat; a command is not.
        Reply::Lost if is_run => RunOutcome::Lost,
        Reply::Lost => RunOutcome::Fallback,
    }
}

fn is_daemon_routed_cmd(cmd: &str) -> bool {
    matches!(
        cmd,
        "run" | "get" | "search" | "stats" | "diff" | "map" | "code" | "graph"
    )
}

fn run_fallback_piped(args: &[String], stdin_bytes: &[u8]) -> i32 {
    let parts = ctx_cmd_parts();
    let Some((prog, prefix_args)) = parts.split_first() else {
        return 1;
    };
    let mut cmd = Command::new(prog);
    cmd.args(prefix_args)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    let Ok(mut child) = cmd.spawn() else {
        return 1;
    };
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(stdin_bytes);
    }
    match child.wait() {
        Ok(status) => status.code().unwrap_or(1),
        Err(_) => 1,
    }
}

fn run_fallback_inherit(args: &[String]) -> i32 {
    let parts = ctx_cmd_parts();
    let Some((prog, prefix_args)) = parts.split_first() else {
        return 1;
    };
    let mut cmd = Command::new(prog);
    cmd.args(prefix_args)
        .args(args)
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    match cmd.status() {
        Ok(status) => status.code().unwrap_or(1),
        Err(_) => 1,
    }
}

fn main() {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let mut socket_opt: Option<PathBuf> = None;
    let mut pos: Vec<String> = Vec::new();
    let mut i = 0;
    while i < raw_args.len() {
        let a = &raw_args[i];
        if a == "--socket" && i + 1 < raw_args.len() {
            socket_opt = Some(PathBuf::from(&raw_args[i + 1]));
            i += 2;
        } else if let Some(val) = a.strip_prefix("--socket=") {
            socket_opt = Some(PathBuf::from(val));
            i += 1;
        } else {
            pos.push(a.clone());
            i += 1;
        }
    }

    if socket_opt.is_none() {
        if let Ok(env_sock) = env::var("CTX_DAEMON_SOCKET") {
            if !env_sock.trim().is_empty() {
                socket_opt = Some(PathBuf::from(env_sock));
            }
        }
    }

    let hook_args: Option<(&str, &str)> = match pos.as_slice() {
        [cmd, flavor, stage] if cmd == "hook" => Some((flavor.as_str(), stage.as_str())),
        _ => None,
    };

    if let Some((flavor, stage)) = hook_args {
        let mut stdin_bytes = Vec::new();
        let _ = io::stdin().read_to_end(&mut stdin_bytes);
        if let Some(sock_path) = &socket_opt {
            if let Ok(payload_raw) = std::str::from_utf8(&stdin_bytes) {
                let cwd = env::current_dir()
                    .ok()
                    .and_then(|p| p.to_str().map(ToOwned::to_owned))
                    .unwrap_or_default();
                if let Some((code, stdout)) =
                    try_daemon_hook(sock_path, flavor, stage, &cwd, payload_raw)
                {
                    let mut out = io::stdout().lock();
                    let _ = out.write_all(stdout.as_bytes());
                    let _ = out.flush();
                    std::process::exit(code);
                }
            }
        }
        let exit_code = run_fallback_piped(&pos, &stdin_bytes);
        std::process::exit(exit_code);
    }

    if let (Some(sock_path), Some(cmd_name)) = (&socket_opt, pos.first().map(String::as_str)) {
        if is_daemon_routed_cmd(cmd_name) {
            let cwd = env::current_dir()
                .ok()
                .and_then(|p| p.to_str().map(ToOwned::to_owned))
                .unwrap_or_default();
            match try_daemon_run(sock_path, &pos, &cwd) {
                RunOutcome::Done(code, stdout, stderr) => {
                    if !stderr.is_empty() {
                        let mut err = io::stderr().lock();
                        let _ = err.write_all(stderr.as_bytes());
                        let _ = err.flush();
                    }
                    if !stdout.is_empty() {
                        let mut out = io::stdout().lock();
                        let _ = out.write_all(stdout.as_bytes());
                        let _ = out.flush();
                    }
                    std::process::exit(code);
                }
                RunOutcome::Lost => {
                    let mut err = io::stderr().lock();
                    let _ = err.write_all(
                        b"ctx-client: the daemon took this ctx run but its answer was lost; \
                          not running it a second time (it may still be running)\n",
                    );
                    let _ = err.flush();
                    std::process::exit(1);
                }
                RunOutcome::Fallback => {}
            }
        }
    }

    let exit_code = run_fallback_inherit(&pos);
    std::process::exit(exit_code);
}
