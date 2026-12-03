"""Runs BADDIE on a schedule with Windows Task Scheduler. The task is created and read with PowerShell."""

import subprocess
from pathlib import Path

TASK_NAME = "BADDIE"
# After you sign in, wait this long before a catch-up run so Wi-Fi and startup apps settle first.
LOGON_DELAY = "PT2M"


def powershell(script: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """Runs PowerShell without opening a window, so a run never takes focus from a game or anything else."""
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, timeout=timeout, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def notify(title: str, body: str) -> None:
    """Shows a Windows notification. During a full-screen game, Windows holds it in the notification center."""
    script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
    [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text = $xml.GetElementsByTagName('text')
$text[0].AppendChild($xml.CreateTextNode({quoted(title)})) > $null
$text[1].AppendChild($xml.CreateTextNode({quoted(body)})) > $null
$app = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($xml))
"""
    powershell(script, timeout=30)


def python_path(root: Path) -> Path:
    # pythonw has no console window, so a run never flashes one on screen.
    return root / ".venv" / "Scripts" / "pythonw.exe"


def install_script(root: Path, run_times: tuple[str, ...]) -> str:
    # The task runs only while you are signed in, so it needs no saved password.
    # The sign-in trigger catches up a run missed while the PC was shut down. Windows does not always do that
    # itself after Fast Startup. --scheduled makes that run exit at once if a run already happened since the last slot.
    triggers = ", ".join(f"(New-ScheduledTaskTrigger -Daily -At {quoted(at)})" for at in run_times)
    return f"""
$ErrorActionPreference = 'Stop'
$logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$logon.Delay = {quoted(LOGON_DELAY)}
$action = New-ScheduledTaskAction -Execute {quoted(str(python_path(root)))} -Argument '-m baddie auto --scheduled' `
    -WorkingDirectory {quoted(str(root))}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName {quoted(TASK_NAME)} -Action $action -Trigger @({triggers}, $logon) -Settings $settings `
    -Description 'Finds new jobs and prepares applications. Never submits anything.' -Force > $null
"""


def install(root: Path, run_times: tuple[str, ...]) -> str | None:
    """Creates or replaces the task. Returns why it failed, or None."""
    if not python_path(root).exists():
        return ".venv\\Scripts\\pythonw.exe is missing. Run: uv sync"
    result = powershell(install_script(root, run_times))
    return result.stderr.strip() if result.returncode else None


def remove() -> bool:
    """Deletes the task. Returns False when there was none."""
    return powershell(f"Unregister-ScheduledTask -TaskName {quoted(TASK_NAME)} -Confirm:$false").returncode == 0


def status() -> str | None:
    """The last and next run as Windows reports them, or None when the task is not installed."""
    result = powershell(
        f"$i = Get-ScheduledTaskInfo -TaskName {quoted(TASK_NAME)}; "
        "'Last run: ' + $(if ($i.LastRunTime.Year -lt 2000) {'never'} else {$i.LastRunTime}) + "
        "' (result ' + $i.LastTaskResult + ')'; 'Next run: ' + $i.NextRunTime"
    )
    return result.stdout.strip() if result.returncode == 0 else None
