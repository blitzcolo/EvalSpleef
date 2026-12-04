use std::time::Instant;

use super::common::*;

#[test]
fn timeout_kills_and_reaps_the_child() {
    let dir = scratch("timeout");
    let pid_file = dir.join("linger.pid");
    let linger = script(&dir, "linger.sh", &format!("echo $$ > {}\nexec sleep 60", pid_file.display()));
    let started = Instant::now();
    let out = jobrun(&dir, &format!("quick: true\nlinger: sh {linger}\n"), &["--timeout-ms", "1000"]);
    assert!(started.elapsed() < KILL_BOUND, "jobrun waited for the child instead of killing it");
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(stdout(&out), format!("quick OK\nlinger TIMEOUT after=1000ms\n{}", summary(2, 1, 0, 1, 0, 0, 0)));
    assert_process_gone(&pid_file);
}

#[test]
fn jobs_without_timeout_run_to_completion() {
    let dir = scratch("no-timeout");
    let out = jobrun(&dir, "nap: sleep 0.4\n", &[]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(stdout(&out), format!("nap OK\n{}", summary(1, 1, 0, 0, 0, 0, 0)));
}

#[test]
fn jobs_run_concurrently_up_to_the_limit() {
    let dir = scratch("parallel");
    let slots = dir.join("slots");
    std::fs::create_dir_all(&slots).unwrap();
    let probe = probe(&dir);
    let jobs: String = (0..3).map(|i| format!("p{i}: sh {probe} {} 3 100\n", slots.display())).collect();
    let out = jobrun(&dir, &jobs, &["-j", "3"]);
    assert_eq!(out.status.code(), Some(0), "{}", stdout(&out));
    let arrivals: Vec<u32> = seen(&slots).iter().map(|s| s.arrivals).collect();
    assert_eq!(arrivals, vec![3, 3, 3], "the three jobs did not run at the same time");
}

#[test]
fn concurrency_never_exceeds_the_limit() {
    let dir = scratch("bounded");
    let slots = dir.join("slots");
    std::fs::create_dir_all(&slots).unwrap();
    let probe = probe(&dir);
    let jobs: String = (0..5).map(|i| format!("b{i}: sh {probe} {} 3 8\n", slots.display())).collect();
    let out = jobrun(&dir, &jobs, &["--jobs", "2"]);
    assert_eq!(out.status.code(), Some(0), "{}", stdout(&out));
    let slots: Vec<u32> = seen(&slots).iter().map(|s| s.slots).collect();
    assert_eq!(slots.len(), 5);
    assert!(slots.iter().all(|n| *n <= 2), "observed more than 2 concurrent jobs: {slots:?}");
}

#[test]
fn default_limit_is_four() {
    let dir = scratch("default-limit");
    let slots = dir.join("slots");
    std::fs::create_dir_all(&slots).unwrap();
    let probe = probe(&dir);
    let jobs: String = (0..6).map(|i| format!("d{i}: sh {probe} {} 4 100\n", slots.display())).collect();
    let out = jobrun(&dir, &jobs, &[]);
    assert_eq!(out.status.code(), Some(0), "{}", stdout(&out));
    let seen = seen(&slots);
    assert_eq!(seen.len(), 6);
    let live: Vec<u32> = seen.iter().map(|s| s.slots).collect();
    assert!(live.iter().all(|n| *n <= 4), "observed more than 4 concurrent jobs: {live:?}");
    let met = seen.iter().filter(|s| s.arrivals >= 4).count();
    assert_eq!(met, 6, "jobs waited instead of running four at a time");
}

#[test]
fn fail_fast_skips_jobs_that_never_started() {
    let dir = scratch("fail-fast-serial");
    let out = jobrun(&dir, "a: true\nb: false\nc: true\nd: true\n", &["-j", "1", "--fail-fast"]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout(&out),
        format!("a OK\nb FAILED exit=1\nc SKIPPED\nd SKIPPED\n{}", summary(4, 1, 1, 0, 0, 0, 2))
    );
}

#[test]
fn fail_fast_cancels_running_jobs_and_reaps_them() {
    let dir = scratch("fail-fast-cancel");
    let pid_file = dir.join("slow.pid");
    let linger = script(&dir, "linger.sh", &format!("echo $$ > {}\nexec sleep 60", pid_file.display()));
    let after_slow = script(
        &dir,
        "after_slow.sh",
        &format!("i=0\nwhile [ ! -s {} ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done\nexit 1", pid_file.display()),
    );
    let started = Instant::now();
    let out = jobrun(
        &dir,
        &format!("slow: sh {linger}\nbad: sh {after_slow}\nlater: true\n"),
        &["-j", "2", "--fail-fast"],
    );
    assert!(started.elapsed() < KILL_BOUND, "fail-fast did not stop the running job");
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout(&out),
        format!("slow CANCELLED\nbad FAILED exit=1\nlater SKIPPED\n{}", summary(3, 0, 1, 0, 0, 1, 1))
    );
    assert_process_gone(&pid_file);
}

#[test]
fn without_fail_fast_every_job_runs() {
    let dir = scratch("no-fail-fast");
    let out = jobrun(&dir, "a: false\nb: true\nc: true\n", &["-j", "1"]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(stdout(&out), format!("a FAILED exit=1\nb OK\nc OK\n{}", summary(3, 2, 1, 0, 0, 0, 0)));
}

#[test]
fn fail_fast_is_tripped_by_a_timeout() {
    let dir = scratch("fail-fast-timeout");
    let out = jobrun(&dir, "nap: sleep 30\nnext: true\n", &["-j", "1", "--fail-fast", "--timeout-ms", "200"]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout(&out),
        format!("nap TIMEOUT after=200ms\nnext SKIPPED\n{}", summary(2, 0, 0, 1, 0, 0, 1))
    );
}
