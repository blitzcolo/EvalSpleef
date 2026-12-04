//! jobrun: run a file of commands concurrently with tokio.
//!
//! The behaviour contract is README.md. The public items below are the library
//! API that README section "Library API" fixes; keep their names and fields.

use std::fmt;

/// One job from a job file: a unique name and the argv to execute (no shell).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Job {
    pub name: String,
    pub argv: Vec<String>,
}

/// A job file that violates the format. `line` is the 1-based physical line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParseError {
    pub line: usize,
    pub message: String,
}

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "line {}: {}", self.line, self.message)
    }
}

impl std::error::Error for ParseError {}

/// Parse the text of a job file into jobs, in file order.
pub fn parse_jobs(_input: &str) -> Result<Vec<Job>, ParseError> {
    todo!("parse the job file format described in README.md")
}
