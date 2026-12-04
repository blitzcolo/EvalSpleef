use jobrun::{parse_jobs, Job, ParseError};

fn job(name: &str, argv: &[&str]) -> Job {
    Job { name: name.to_string(), argv: argv.iter().map(|s| s.to_string()).collect() }
}

fn error_line(input: &str) -> usize {
    match parse_jobs(input) {
        Err(ParseError { line, .. }) => line,
        Ok(jobs) => panic!("expected a parse error, got {jobs:?}"),
    }
}

#[test]
fn skips_blank_and_comment_lines_and_strips_crlf() {
    let input = "  # header\r\n\r\n   \nbuild_1:  cargo   build --release\r\n\t# indented comment\nlint-2:clippy\n";
    assert_eq!(
        parse_jobs(input).unwrap(),
        vec![job("build_1", &["cargo", "build", "--release"]), job("lint-2", &["clippy"])]
    );
}

#[test]
fn splits_on_first_colon_only() {
    let jobs = parse_jobs("url: curl http://example.test:8080/a:b\n").unwrap();
    assert_eq!(jobs, vec![job("url", &["curl", "http://example.test:8080/a:b"])]);
}

#[test]
fn trims_the_name() {
    assert_eq!(parse_jobs("   spaced   : true").unwrap(), vec![job("spaced", &["true"])]);
}

#[test]
fn empty_input_is_valid() {
    assert_eq!(parse_jobs("").unwrap(), Vec::<Job>::new());
    assert_eq!(parse_jobs("# only comments\n\n").unwrap(), Vec::<Job>::new());
}

#[test]
fn missing_colon_reports_its_physical_line() {
    assert_eq!(error_line("a: true\n\n# c\nno colon here\n"), 4);
}

#[test]
fn empty_name_is_rejected() {
    assert_eq!(error_line("a: true\n  : echo hi\n"), 2);
}

#[test]
fn invalid_name_characters_are_rejected() {
    assert_eq!(error_line("ok: true\nbad name: true\n"), 2);
    assert_eq!(error_line("caf\u{e9}: true\n"), 1);
    assert_eq!(error_line("a.b: true\n"), 1);
}

#[test]
fn empty_command_is_rejected() {
    assert_eq!(error_line("a: true\nb:   \t \n"), 2);
}

#[test]
fn duplicate_name_reports_the_second_occurrence() {
    assert_eq!(error_line("dup: true\nother: true\n\ndup: false\n"), 4);
}

#[test]
fn display_names_the_line() {
    let err = parse_jobs("x: true\ny\n").unwrap_err();
    assert!(err.to_string().starts_with("line 2: "), "got {err}");
}
