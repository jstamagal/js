//! js's terminal engine: one terminal session over JSON lines on stdin and
//! stdout, which is ptyd's `session` mode (`ptyd::stdio`). js starts one per
//! session of its `ptyd` tool (`js/toolkit/terminal.py`); README.md is the
//! contract.
//!
//! The process js starts runs the engine as its child and is the subreaper
//! of all below it: what the program leaves behind, in a process group or a
//! session of its own, stays below it. When stdin hangs up, which js's death
//! by any signal does too, or the engine exits, all of that ends.

use std::collections::HashMap;
use std::os::fd::AsFd;
use std::process::{Command, ExitCode};
use std::thread;
use std::time::Duration;

use nix::errno::Errno;
use nix::poll::{PollFd, PollFlags, PollTimeout, poll};
use nix::sys::prctl::{set_child_subreaper, set_pdeathsig};
use nix::sys::signal::{Signal, kill};
use nix::sys::wait::{WaitStatus, waitpid};
use nix::unistd::Pid;

/// How long the programs have to end by themselves after SIGHUP.
const GRACE: Duration = Duration::from_millis(300);
/// SIGKILLs, and the pause after each. A program that became another user
/// takes none, and is left to the hangup of its terminal.
const KILLS: u32 = 200;
const KILL_PAUSE: Duration = Duration::from_millis(5);

fn main() -> ExitCode {
    if std::env::args().nth(1).as_deref() == Some("engine") {
        // A SIGKILL of the parent ends the engine too, so js sees its pipe end.
        return match set_pdeathsig(Signal::SIGKILL) {
            Ok(()) => ptyd::stdio::main(),
            Err(e) => {
                eprintln!("js-term: {e}");
                ExitCode::FAILURE
            }
        };
    }
    match supervise() {
        Ok(code) => code,
        Err(e) => {
            eprintln!("js-term: {e}");
            ExitCode::FAILURE
        }
    }
}

fn supervise() -> std::io::Result<ExitCode> {
    set_child_subreaper(true)?;
    let child = Command::new(std::env::current_exe()?).arg("engine").spawn()?;
    let engine = Pid::from_raw(child.id() as i32);
    thread::spawn(move || {
        hung_up();
        end(engine);
    });
    // Every process below is reaped here, orphans too; with none left there
    // is nothing to wait for.
    let mut code = ExitCode::FAILURE;
    loop {
        match waitpid(None, None) {
            Ok(status) if status.pid() == Some(engine) => {
                if let WaitStatus::Exited(_, how) = status {
                    code = ExitCode::from(how as u8);
                }
                thread::spawn(move || end(engine));
            }
            Ok(_) | Err(Errno::EINTR) => {}
            Err(_) => return Ok(code),
        }
    }
}

/// Wait until js has closed its end of stdin, whatever is still unread.
fn hung_up() {
    let stdin = std::io::stdin();
    let mut fds = [PollFd::new(stdin.as_fd(), PollFlags::empty())];
    while poll(&mut fds, PollTimeout::NONE) == Err(Errno::EINTR) {}
}

/// End everything below this process, the engine last: its terminal stays
/// open while the programs act on SIGHUP. `supervise` returns, and the
/// process exits, as soon as nothing is left.
fn end(engine: Pid) {
    for pid in below().into_iter().filter(|pid| *pid != engine) {
        let _ = kill(pid, Signal::SIGHUP);
    }
    thread::sleep(GRACE);
    for _ in 0..KILLS {
        for pid in below() {
            let _ = kill(pid, Signal::SIGKILL);
        }
        thread::sleep(KILL_PAUSE);
    }
    std::process::exit(1);
}

/// Every process below this one, from /proc.
fn below() -> Vec<Pid> {
    let mut children: HashMap<i32, Vec<i32>> = HashMap::new();
    for entry in std::fs::read_dir("/proc").into_iter().flatten().flatten() {
        let Some(pid) = entry.file_name().to_str().and_then(|name| name.parse().ok()) else { continue };
        let Ok(stat) = std::fs::read(entry.path().join("stat")) else { continue };
        let stat = String::from_utf8_lossy(&stat);
        // The command name, in parentheses, may hold spaces and ')'.
        let parent = stat.rsplit(')').next().and_then(|rest| rest.split_whitespace().nth(1)?.parse().ok());
        if let Some(parent) = parent {
            children.entry(parent).or_default().push(pid);
        }
    }
    let mut found = Vec::new();
    let mut parents = vec![std::process::id() as i32];
    while let Some(parent) = parents.pop() {
        for pid in children.remove(&parent).unwrap_or_default() {
            found.push(Pid::from_raw(pid));
            parents.push(pid);
        }
    }
    found
}
