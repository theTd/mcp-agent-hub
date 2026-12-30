use super::checkout;
use crate::cache::Cache;
use serde_json::{json, Value};
use std::{path::Path, sync::LazyLock, time::Duration};
static CACHE: LazyLock<Cache<Value>> =
    LazyLock::new(|| Cache::new(|path| resolve(Path::new(path)).unwrap_or_default()));
fn resolve(path: &Path) -> Option<Value> {
    let mut pins = vec![];
    let cwd = checkout::local(path, &mut pins)?;
    let root = cwd
        .ancestors()
        .find(|d| d.join(".git").symlink_metadata().is_ok())?;
    let common = checkout::shared(root, &mut pins, true)?;
    if !common.join("HEAD").is_file() {
        return None;
    }
    let project = if common.ends_with(".git") {
        common.parent()?
    } else {
        common.as_path()
    };
    let name = project.file_name().or_else(|| root.file_name())?.to_str()?;
    let label = if project == common {
        name.strip_suffix(".git").unwrap_or(name)
    } else {
        name
    };
    let linked = common != root.join(".git");
    Some(
        json!({"git_root":root,"git_project_root":project,"git_repo_label":label,
        "worktree_name":root.file_name().and_then(|s|s.to_str()).filter(|_|linked)}),
    )
}
pub fn attach(row: &mut Value) {
    let identity = row["cwd"]
        .as_str()
        .map(|p| CACHE.get(p, Duration::from_secs(30)).0)
        .unwrap_or_default();
    for field in [
        "git_root",
        "git_project_root",
        "git_repo_label",
        "worktree_name",
    ] {
        row[field] = identity[field].clone();
    }
}

#[test]
fn nested_checkout_and_reciprocal_link_share_project() {
    use std::fs;
    let dir = std::env::temp_dir().join(crate::contract::id("parity-git-"));
    let main = dir.join("project");
    let linked = dir.join("feature");
    let admin = main.join(".git/worktrees/feature");
    fs::create_dir_all(&admin).unwrap();
    fs::create_dir_all(linked.join("src")).unwrap();
    fs::write(main.join(".git/HEAD"), "ref: refs/heads/main").unwrap();
    fs::write(linked.join(".git"), format!("gitdir: {}", admin.display())).unwrap();
    fs::write(admin.join("commondir"), "../..").unwrap();
    fs::write(
        admin.join("gitdir"),
        linked.join(".git").display().to_string(),
    )
    .unwrap();
    let a = resolve(&main).unwrap();
    let b = resolve(&linked.join("src")).unwrap();
    assert_eq!(a["git_project_root"], b["git_project_root"]);
    assert!(a["worktree_name"].is_null());
    assert_eq!(b["git_repo_label"], "project");
    assert_eq!(b["worktree_name"], "feature");
    fs::remove_dir_all(dir).unwrap();
}
