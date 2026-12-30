mod cli;
/// Asks the supervisor for a fresh process.
const RESTART: i32 = 75;

#[tokio::main(worker_threads = 2)]
async fn main() {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    let result = match args.first().map(String::as_str) {
        Some("serve") => {
            // A background launcher may pass on "ignore Ctrl+C". The terminals would inherit it.
            // SAFETY: no handler is passed, so no pointer is kept.
            let _ = unsafe { windows::Win32::System::Console::SetConsoleCtrlHandler(None, false) };
            match hub_runtime::serve(&args[1..]).await {
                Ok(true) => std::process::exit(RESTART),
                result => result.map(drop),
            }
        }
        Some("account") => hub_runtime::account(&args[1..]),
        Some("import") => hub_runtime::import::run(&args[1..]),
        None | Some("--help" | "-h") => {
            println!("hub serve --help");
            println!("hub account login --profile FILE --data-dir DIR --account ID [--online [--hub-url http://127.0.0.1:PORT]]");
            cli::run(args).await
        }
        _ => cli::run(args).await,
    };
    if let Err(error) = result {
        eprintln!("{error}");
        std::process::exit(3)
    }
}
