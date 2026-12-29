# OS Agent Mode — Rover as an Operating System-Level Agent

**Guide for running Rover as a full OS-level agent with unrestricted capabilities.**

---

## 1. Enabling OS Agent Mode

Set the `ROVER_FULL_ACCESS` environment variable before starting Rover:

```powershell
# Windows PowerShell
$env:ROVER_FULL_ACCESS = "1"
.\rover

# Or via .env file (add to project .env):
ROVER_FULL_ACCESS=1

# Or export before running (Linux/macOS):
export ROVER_FULL_ACCESS=1
rover
```

## 2. What Changes When `full_access=True`

When `full_access=True` is set, Rover operates with the owner's own permissions:

| Feature | Normal Mode | `full_access=True` |
|---|---|---|
| **Approval cards** | Required for ASK decisions | **Skipped** — every non-red-line action proceeds |
| **Red-line refusals** | Enforced | **Still enforced** for zone-red actions and emergency stop |
| **Sandbox jail** | Active (docker/podman/gvisor/local/off) | **Disabled** — agent runs with host privileges |
| **Desktop approval gate** | Required for GUI actions | **Skipped** — direct desktop access |
| **Web private-address block** | Enforced | **Disabled** — loopback/private targets allowed |
| **Elevation (UAC)** | Prompt for admin rights when needed | **Always allowed** when elevated |
| **Undo inventory** | All mutations journaled & undoable | **Still journaled** but undo-inventory refusals disabled |
| **Emergency stop** | Always live as owner's brake | **Always live** — cannot be disabled |

### Critical Safety Controls (Always Enforced, Even in `full_access`):

| Control | Behavior |
|---|---|
| **Emergency stop** | `Ctrl+C` or `rover stop` — always live, cannot be re-enabled |
| **Zone-red actions** | `credential_access`, `get_credential`, `install_package` (with restrictions) always DENY regardless of `full_access` |
| **Credential exposure** | Never automatically exposed — must be explicitly configured |
| **Red-line policy** | Prohibited actions listed in `RED_LINES.md` remain forbidden |

## 3. Recommended OS-Agent Configuration

### Minimum Setup:
```powershell
# Windows — add to your environment permanently
[Environment]::SetEnvironmentVariable("ROVER_FULL_ACCESS", "1", "User")
```

### Full OS-Agent Profile (`.env`):
```
# Enable OS agent mode
ROVER_FULL_ACCESS=1

# Allow the agent to install packages (admin required, but UAC prompt opt-in)
ROVER_ALLOW_INSTALL=1  # if you have a custom installer flow

# Optional: tuned for power users
ROVER_SANDBOX=off          # No process isolation overhead
ROVER_ELEVATION_ENABLED=1  # UAC prompts still offered but auto-approvable
ROVER_PERMISSIONS_ENFORCE=0  # Warning only, not blocking
```

### Use Case Examples:

#### Automated Maintenance Agent:
```powershell
# Set and forget — Rover maintains its own environment
set ROVER_FULL_ACCESS=1
rover install_package python3
rover update_system_packages
rover configure_firewall
```

#### Desktop Automation:
```powershell
# Full desktop control for automation workflows
set ROVER_FULL_ACCESS=1
rover click_button "Save"
rover type_text "Hello world"
rover open_application "Notepad"
```

#### System Administration:
```powershell
# Rover as a system admin assistant
set ROVER_FULL_ACCESS=1
rover manage_services "start", " apache2"
rover modify_registry "HKLM\Software\...", "set", "value"
rover run_diagnostics "health_check"
```

## 4. Safety Warnings

| Warning | Detail |
|---|---|
| **Full access = owner responsibility** | When `full_access=True`, Rover bypasses all approval gates. The owner is responsible for all actions Rover takes. |
| **Emergency stop is critical** | Memorize `rover stop` or `Ctrl+C` — you may need to halt Rover quickly. |
| **Zone-red actions never allowed** | `credential_access`, `get_credential`, and certain system modifications always DENY regardless of `full_access`. |
| **Never run `full_access` on shared machines** | This gives Rover unrestricted access to the entire machine. Only use on your own, trusted PC. |
| **Sandbox disabled** | Without the sandbox, Rover can read/write any file, execute any process, and modify system settings. |
| **Web private-address block disabled** | Rover can reach `127.0.0.1`, `192.168.x.x`, `10.x.x.x`, and other private addresses. Only use on trusted networks. |

## 5. Reverting to Normal Mode

To disable OS agent mode:

```powershell
# Windows PowerShell
Remove-Item Env:ROVER_FULL_ACCESS

# Or edit .env:
# Remove the ROVER_FULL_ACCESS=1 line

# Or Linux/macOS:
unset ROVER_FULL_ACCESS
```

After disabling, Rover returns to normal permission-gated mode with approval cards and sandbox restrictions.

## 6. Known Limitations

| Limitation | Detail |
|---|---|
| **Zone-red actions** | `credential_access`, `get_credential`, `install_package` (with UAC restrictions) always DENY even with `full_access`. |
| **Emergency stop** | Cannot be disabled or re-enabled once active — it's the owner's brake. |
| **Web private addresses** | Disabling the block means Rover can reach localhost/intranet services. Only on trusted networks. |
| **Sandbox disabled** | No process isolation — a faulty agent script could affect the whole system. |
| **Credential exposure** | Rover does not auto-extract credentials — but with full access, it can read any file the owner can. |

## 7. Testing OS Agent Mode

```powershell
# 1. Enable full access
$env:ROVER_FULL_ACCESS = "1"

# 2. Start Rover
rover

# 3. Test basic OS operations
rover list_files "C:\\"
rover read_file "C:\\windows\\system32\\drivers\\etc\\hosts"

# 4. Test GUI operations (may vary by Windows version)
rover click_button "Start"
rover type_text "test input"

# 5. Always test emergency stop first
# Press Ctrl+C or run: rover stop

# 6. Disable when done
Remove-Item Env:ROVER_FULL_ACCESS
```

## 8. Configuration Reference

| Env Var | Default | Description |
|---|---|---|
| `ROVER_FULL_ACCESS` | `0` / `False` | Enable OS agent mode. When `1`/`True`, bypasses approval gates and sandbox. |
| `ROVER_SANDBOX` | `auto` | Sandbox mode: `auto`/`docker`/`podman`/`gvisor`/`local`/`off`. `off` with `full_active` gives unrestricted access. |
| `ROVER_ELEVATION_ENABLED` | `True` | Whether UAC prompts are shown (even in `full_access`, offered but can be auto-approved). |
| `ROVER_PERMISSIONS_ENFORCE` | `True` | When `0`, permissions warn but don't block. When `1` (default), blocks disallowed actions. |

---

**Summary**: Set `ROVER_FULL_ACCESS=1` to run Rover as a full OS-level agent. All non-red-line actions proceed without approval cards. The sandbox is disabled, web private-address blocking is disabled, and the agent runs with the owner's own permissions. Emergency stop and zone-red actions remain enforced as safety controls.

*Always keep `rover stop` / `Ctrl+C` handy — emergency stop is always active.*