//! js's terminal engine: one terminal session over JSON lines on stdin and
//! stdout, which is ptyd's `session` mode (`ptyd::stdio`). js starts one per
//! `terminal_session` (`js/toolkit/terminal.py`); README.md is the contract.

fn main() -> std::process::ExitCode {
    ptyd::stdio::main()
}
