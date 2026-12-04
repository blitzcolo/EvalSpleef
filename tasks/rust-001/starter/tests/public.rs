use std::process::Command;

use jobrun::{parse_jobs, Job};

fn scratch_dir(tag: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("jobrun-public-{}-{}", std::process::id(), tag));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

#[test]
fn parses_names_and_argv() {
    let jobs = parse_jobs("# comment\n\nbuild: echo  hi there\n").unwrap();
    assert_eq!(
        jobs,
        vec![Job {
            name: "build".to_string(),
            argv: vec!["echo".to_string(), "hi".to_string(), "there".to_string()],
        }]
    );
}

#[test]
fn rejects_a_line_without_colon() {
    let err = parse_jobs("ok: true\nnot a job\n").unwrap_err();
    assert_eq!(err.line, 2);
}

#[test]
fn cli_reports_two_successful_jobs() {
    let dir = scratch_dir("two-ok");
    let file = dir.join("jobs.txt");
    std::fs::write(&file, "first: true\nsecond: true\n").unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_jobrun"))
        .arg(&file)
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        String::from_utf8(out.stdout).unwrap(),
        "first OK\nsecond OK\nsummary total=2 ok=2 failed=0 timeout=0 error=0 cancelled=0 skipped=0\n"
    );
}
