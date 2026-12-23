"""Google Mobly multi-device & Desktop+Phone paired E2E test suite."""

from __future__ import annotations

import time
from pathlib import Path

from mobly import asserts, base_test, test_runner
from mobly.controllers import android_device

from testbench.capture.logs import ComponentLogCollector
from testbench.config_loader import load_config
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.desktop_cua import DesktopCuaController
from testbench.controllers.mobly_android import SafeAndroidController


class PairedDesktopMobileMoblyTest(base_test.BaseTestClass):
    """Coordinates a logged-in Windows Desktop server (JobFinder / PhoneBackup) with physical/emulator Android clients."""

    def setup_class(self) -> None:
        self.cfg = load_config()
        self.project_id = self.user_params.get("project_id", "phonebackup")
        self.project = self.cfg.projects[self.project_id]
        self.ads = self.register_controller(android_device, min_number=1)
        self.aw = AndroidWorldClient(self.cfg.tools.adb)
        self.cua = DesktopCuaController(self.cfg)
        self.safe_ctrls = [SafeAndroidController(self.cfg, ad.serial) for ad in self.ads]

    def test_01_desktop_server_ready(self) -> None:
        asserts.skip_if(self.project.desktop is None, f"{self.project.name} has no desktop companion.")
        assert self.project.desktop is not None
        ok, msg = self.cua.ensure_app_ready(self.project.desktop)
        asserts.assert_true(ok, f"Desktop server not ready: {msg}")

    def test_02_mobile_client_launches_without_crash(self) -> None:
        assert self.project.android is not None
        out_dir = Path(self.log_path) / "paired_artifacts"
        out_dir.mkdir(parents=True, exist_ok=True)

        for ctrl in self.safe_ctrls:
            ready, msg = ctrl.prepare_for_test()
            try:
                asserts.skip_if(not ready, msg)
                app_id = self.project.android.app_id_dev
                if not ctrl.is_app_installed(app_id):
                    app_id = self.project.android.app_id_prod
                asserts.assert_true(ctrl.is_app_installed(app_id), f"{app_id} missing on {ctrl.serial}")

                collector = ComponentLogCollector(self.cfg.tools.adb, self.aw)
                collector.mark_start(ctrl.serial)
                opened = self.aw.open_app(ctrl.serial, app_id)
                asserts.assert_true(opened, f"Failed to launch {app_id} on {ctrl.serial}")
                time.sleep(3.0)

                self.aw.screenshot(ctrl.serial, out_dir / f"{ctrl.serial}_paired.png")
                log_info = collector.collect_android_logs(
                    ctrl.serial, app_id, self.project.component_tags, out_dir / f"{ctrl.serial}_component.log"
                )
                asserts.assert_false(
                    bool(log_info["crash_detected"]),
                    f"Crash detected in {app_id} on {ctrl.serial}; see {log_info['path']}",
                )
            finally:
                ctrl.restore_auto_rotate()


if __name__ == "__main__":
    test_runner.main()
