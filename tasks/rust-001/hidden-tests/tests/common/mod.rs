use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::time::Duration;

pub const KILL_BOUND: Duration = Duration::from_secs(15);

pub fn scratch(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("jobrun-hidden-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

pub fn script(dir: &Path, name: &str, body: &str) -> String {
    let path = dir.join(name);
    std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
    path.display().to_string()
}

pub fn jobrun(dir: &Path, jobs: &str, args: &[&str]) -> Output {
    let file = dir.join("jobs.txt");
    std::fs::write(&file, jobs).unwrap();
    Command::new(env!("CARGO_BIN_EXE_jobrun"))
        .args(args)
        .arg(&file)
        .current_dir(dir)
        .output()
        .unwrap()
}

pub fn stdout(out: &Output) -> String {
    String::from_utf8(out.stdout.clone()).unwrap()
}

pub fn summary(total: u32, ok: u32, failed: u32, timeout: u32, error: u32, cancelled: u32, skipped: u32) -> String {
    format!(
        "summary total={total} ok={ok} failed={failed} timeout={timeout} error={error} cancelled={cancelled} skipped={skipped}\n"
    )
}

pub fn assert_process_gone(pid_file: &Path) {
    let pid = std::fs::read_to_string(pid_file).unwrap();
    let alive = Command::new("sh").args(["-c", &format!("kill -0 {}", pid.trim())]).output().unwrap();
    assert!(!alive.status.success(), "child pid {} still running after jobrun exited", pid.trim());
}

pub fn assert_usage_error(out: &Output, needle: &str) {
    assert_eq!(out.status.code(), Some(2), "stderr: {}", String::from_utf8_lossy(&out.stderr));
    assert!(out.stdout.is_empty(), "stdout must be empty on exit 2: {}", stdout(out));
    let err = String::from_utf8_lossy(&out.stderr);
    assert!(err.starts_with("error: "), "stderr: {err}");
    assert!(err.contains(needle), "stderr {err:?} should contain {needle:?}");
}

pub fn probe(dir: &Path) -> String {
    // A job holds a live `slot.*` marker while it runs and leaves a permanent
    // `arrived.*` marker. It waits until `want` jobs have arrived (or gives up after
    // `tries` polls), then records "<live slots> <arrivals>" before freeing its slot.
    // Every slot is removed only after its owner's snapshot, so the earliest snapshot
    // sees every job that was running at the moment the barrier opened.
    script(
        dir,
        "probe.sh",
        "d=$1; want=$2; tries=$3\nmkdir \"$d/slot.$$\"\ntouch \"$d/arrived.$$\"\ni=0\nwhile [ \"$(ls \"$d\" | grep -c '^arrived\\.')\" -lt \"$want\" ] && [ \"$i\" -lt \"$tries\" ]; do sleep 0.1; i=$((i+1)); done\necho \"$(ls \"$d\" | grep -c '^slot\\.') $(ls \"$d\" | grep -c '^arrived\\.')\" > \"$d/seen.$$\"\nrmdir \"$d/slot.$$\"",
    )
}

pub struct Seen {
    pub slots: u32,
    pub arrivals: u32,
}

pub fn seen(dir: &Path) -> Vec<Seen> {
    std::fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap())
        .filter(|e| e.file_name().to_string_lossy().starts_with("seen."))
        .map(|e| {
            let text = std::fs::read_to_string(e.path()).unwrap();
            let (slots, arrivals) = text.trim().split_once(' ').unwrap();
            Seen { slots: slots.parse().unwrap(), arrivals: arrivals.parse().unwrap() }
        })
        .collect()
}
