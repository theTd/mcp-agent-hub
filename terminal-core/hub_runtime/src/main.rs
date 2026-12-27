mod cli;
#[tokio::main(worker_threads = 2)]
async fn main() {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    let result = match args.first().map(String::as_str) {
        Some("serve") => hub_runtime::serve(&args[1..]).await,
        None | Some("--help" | "-h") => {
            println!("hub serve --listen 127.0.0.1:0 --profile FILE --data-dir DIR");
            cli::run(args).await
        }
        _ => cli::run(args).await,
    };
    if let Err(error) = result {
        eprintln!("{error}");
        std::process::exit(3)
    }
}
