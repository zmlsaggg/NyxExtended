// Embeds the Nyx icon and version information, so Explorer, Task Manager and
// Settings > Apps show a proper name and icon.
fn main() {
    let env = |k: &str| std::env::var(k).unwrap_or_default();
    let icon = std::path::Path::new(&env("CARGO_MANIFEST_DIR")).join("../installer/nyx.ico");
    let version = std::env::var("NYX_APP_VERSION").unwrap_or_else(|_| env("CARGO_PKG_VERSION"));
    let mut nums = version.split(['.', '-', '+']).map(|n| n.parse::<u16>().unwrap_or(0));
    let (a, b, c) = (nums.next().unwrap_or(0), nums.next().unwrap_or(0), nums.next().unwrap_or(0));
    let rc = format!(
        r#"1 ICON "{icon}"
1 VERSIONINFO
FILEVERSION {a},{b},{c},0
PRODUCTVERSION {a},{b},{c},0
FILEOS 0x40004L
FILETYPE 0x1L
BEGIN
  BLOCK "StringFileInfo"
  BEGIN
    BLOCK "040904B0"
    BEGIN
      VALUE "CompanyName", "NyxExtended"
      VALUE "FileDescription", "Nyx"
      VALUE "FileVersion", "{version}"
      VALUE "InternalName", "nyx"
      VALUE "OriginalFilename", "nyx.exe"
      VALUE "ProductName", "Nyx"
      VALUE "ProductVersion", "{version}"
    END
  END
  BLOCK "VarFileInfo"
  BEGIN
    VALUE "Translation", 0x409, 1200
  END
END
"#,
        icon = icon.display().to_string().replace('\\', "/"),
    );
    let out = std::path::Path::new(&env("OUT_DIR")).join("resources.rc");
    std::fs::write(&out, rc).expect("write resources.rc");
    embed_resource::compile(&out, embed_resource::NONE).manifest_optional().expect("compile resources");
    println!("cargo:rerun-if-changed=../installer/nyx.ico");
    println!("cargo:rerun-if-env-changed=NYX_APP_VERSION");
}
