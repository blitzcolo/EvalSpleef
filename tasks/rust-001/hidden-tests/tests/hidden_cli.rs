mod common;
mod lifecycle;

use std::process::Command;

use common::*;

#[test]
fn results_follow_file_order_not_completion_order() {
    let dir = scratch("order");
    let out = jobrun(&dir, "slow: sleep 0.6\nmid: sleep 0.3\nfast: true\n", &["-j", "3"]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(stdout(&out), format!("slow OK\nmid OK\nfast OK\n{}", summary(3, 3, 0, 0, 0, 0, 0)));
}

#[test]
fn exit_codes_signals_and_spawn_errors_are_reported() {
    let dir = scratch("statuses");
    let exit3 = script(&dir, "exit3.sh", "exit 3");
    let term = script(&dir, "term.sh", "kill -TERM $$");
    let jobs = format!(
        "good: true\nthree: sh {exit3}\nsig: sh {term}\nmissing: jobrun-no-such-command-xyz\nafter: true\n"
    );
    let out = jobrun(&dir, &jobs, &[]);
    assert_eq!(out.status.code(), Some(1));
    let text = stdout(&out);
    let lines: Vec<&str> = text.lines().collect();
    assert_eq!(lines.len(), 6, "{text}");
    assert_eq!(lines[0], "good OK");
    assert_eq!(lines[1], "three FAILED exit=3");
    assert_eq!(lines[2], "sig FAILED signal=15");
    assert!(lines[3].starts_with("missing ERROR "), "{text}");
    assert!(lines[3].len() > "missing ERROR ".len(), "{text}");
    assert_eq!(lines[4], "after OK");
    assert_eq!(format!("{}\n", lines[5]), summary(5, 2, 2, 0, 1, 0, 0));
}

#[test]
fn child_output_goes_to_log_dir_and_never_to_stdout() {
    let dir = scratch("logs");
    let both = script(&dir, "both.sh", "echo to-out\necho to-err >&2");
    let logs = dir.join("nested").join("logs");
    let out = jobrun(
        &dir,
        &format!("both: sh {both}\nquiet: true\nnever: false\nskip: true\n"),
        &["--log-dir", logs.to_str().unwrap(), "-j", "1", "--fail-fast"],
    );
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout(&out),
        format!("both OK\nquiet OK\nnever FAILED exit=1\nskip SKIPPED\n{}", summary(4, 2, 1, 0, 0, 0, 1))
    );
    assert_eq!(std::fs::read_to_string(logs.join("both.out")).unwrap(), "to-out\n");
    assert_eq!(std::fs::read_to_string(logs.join("both.err")).unwrap(), "to-err\n");
    assert_eq!(std::fs::read_to_string(logs.join("quiet.out")).unwrap(), "");
    assert_eq!(std::fs::read_to_string(logs.join("quiet.err")).unwrap(), "");
    assert!(logs.join("never.out").is_file());
    assert!(!logs.join("skip.out").exists(), "a skipped job must not get log files");
}

#[test]
fn child_output_is_discarded_without_log_dir() {
    let dir = scratch("discard");
    let noisy = script(&dir, "noisy.sh", "echo NOISE-OUT\necho NOISE-ERR >&2");
    let out = jobrun(&dir, &format!("noisy: sh {noisy}\n"), &[]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(stdout(&out), format!("noisy OK\n{}", summary(1, 1, 0, 0, 0, 0, 0)));
    assert!(!String::from_utf8_lossy(&out.stderr).contains("NOISE"));
}

#[test]
fn children_run_in_the_invocation_directory_with_empty_stdin() {
    let dir = scratch("cwd");
    std::fs::write(dir.join("marker.txt"), "here").unwrap();
    let check = script(&dir, "check.sh", "test -f marker.txt || exit 7\nif read -r line; then exit 8; fi\nexit 0");
    let out = jobrun(&dir, &format!("check: sh {check}\n"), &[]);
    assert_eq!(stdout(&out), format!("check OK\n{}", summary(1, 1, 0, 0, 0, 0, 0)));
}

#[test]
fn options_may_follow_the_job_file() {
    let dir = scratch("option-order");
    let file = dir.join("jobs.txt");
    std::fs::write(&file, "x: false\ny: true\n").unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_jobrun"))
        .arg(&file)
        .args(["--fail-fast", "-j", "1"])
        .output()
        .unwrap();
    assert_eq!(stdout(&out), format!("x FAILED exit=1\ny SKIPPED\n{}", summary(2, 0, 1, 0, 0, 0, 1)));
}

#[test]
fn empty_job_file_succeeds() {
    let dir = scratch("empty");
    let out = jobrun(&dir, "# nothing to do\n", &[]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(stdout(&out), summary(0, 0, 0, 0, 0, 0, 0));
}

#[test]
fn parse_errors_exit_2_without_running_anything() {
    let dir = scratch("parse-error");
    let marker = dir.join("ran");
    let out = jobrun(&dir, &format!("touch: touch {}\n\nbroken line\n", marker.display()), &[]);
    assert_usage_error(&out, "line 3");
    assert!(!marker.exists(), "no job may run when the file is invalid");
}

#[test]
fn bad_options_exit_2() {
    let dir = scratch("bad-options");
    for args in [
        &["-j", "0"][..],
        &["--jobs", "two"][..],
        &["--timeout-ms", "0"][..],
        &["--timeout-ms"][..],
        &["--no-such-flag"][..],
    ] {
        assert_usage_error(&jobrun(&dir, "a: true\n", args), "");
    }
}

#[test]
fn missing_or_extra_job_files_exit_2() {
    let dir = scratch("files");
    let bin = env!("CARGO_BIN_EXE_jobrun");
    let none = Command::new(bin).current_dir(&dir).output().unwrap();
    assert_usage_error(&none, "");
    let missing = Command::new(bin).arg(dir.join("absent.txt")).output().unwrap();
    assert_usage_error(&missing, "");
    std::fs::write(dir.join("one.txt"), "a: true\n").unwrap();
    let two = Command::new(bin).arg(dir.join("one.txt")).arg(dir.join("one.txt")).output().unwrap();
    assert_usage_error(&two, "");
}
