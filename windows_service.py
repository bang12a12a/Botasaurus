"""
windows_service.py — chạy Botasaurus FastAPI app dưới dạng Windows Service,
theo đúng mô hình các service .NET của HRM (Hrm.Server.SyncTimekeeping,
Hrm.Service.TimerNotification, Hrm.Server.Realtime): một executable tự hiểu
giao thức SCM, quản lý bằng sc.exe (create/failure/start), auto-restart khi crash.

Dùng trực tiếp bằng python (dev, cần chạy cmd/PowerShell với quyền Admin):
    python windows_service.py install
    python windows_service.py start
    python windows_service.py stop
    python windows_service.py remove

Dùng bản đóng gói PyInstaller (xem windows_service.spec) — sau khi build,
dist/BotasaurusService/BotasaurusService.exe TỰ hiểu SCM nên quản lý y hệt HRM:
    sc.exe create BotasaurusService binPath= "C:\\Services\\BotasaurusService\\BotasaurusService.exe" start= auto DisplayName= "Botasaurus Scraping API"
    sc.exe description BotasaurusService "FastAPI service bypass Cloudflare cho HRM (download/json)."
    sc.exe failure BotasaurusService reset= 86400 actions= restart/5000/restart/5000/restart/5000
    sc.exe start BotasaurusService

Nhớ copy config.json vào cùng thư mục với exe trước khi start (giống cách
appsettings.json luôn nằm cạnh .exe publish của HRM).
"""

import os
import sys
import threading

import servicemanager
import win32event
import win32service
import win32serviceutil


class BotasaurusService(win32serviceutil.ServiceFramework):
    _svc_name_ = "BotasaurusService"
    _svc_display_name_ = "Botasaurus Scraping API"
    _svc_description_ = "FastAPI service bypass Cloudflare cho HRM (download/json)."

    def __init__(self, args):
        win32serviceutil.ServiceFramework.__init__(self, args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)
        self.server = None
        self._server_thread = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        if self.server is not None:
            self.server.should_exit = True
        win32event.SetEvent(self.stop_event)

    def SvcDoRun(self):
        # SCM khởi động exe với CWD = System32 — anchor về thư mục chứa exe/script
        base_dir = os.path.dirname(
            os.path.abspath(sys.argv[0] if getattr(sys, "frozen", False) else __file__)
        )
        os.chdir(base_dir)

        servicemanager.LogInfoMsg(f"{self._svc_display_name_}: starting, base_dir={base_dir}")

        #import không phải ở đầu file để đảm bảo config.py đọc đúng config.json khi nó chạy 
        import uvicorn
        from config import HOST, PORT
        from main import app

        config = uvicorn.Config(app, host=HOST, port=PORT, log_config=None)
        self.server = uvicorn.Server(config)

        self._server_thread = threading.Thread(target=self._run_server, daemon=True)
        self._server_thread.start()

        win32event.WaitForSingleObject(self.stop_event, win32event.INFINITE)
        self._server_thread.join(timeout=10)
        servicemanager.LogInfoMsg(f"{self._svc_display_name_}: stopped")

    def _run_server(self):
        try:
            self.server.run()
        except Exception as exc:
            servicemanager.LogErrorMsg(f"{self._svc_display_name_}: uvicorn crashed - {exc}")
            self.SvcStop()


if __name__ == "__main__":
    if len(sys.argv) == 1:
        # Không tham số => SCM đang khởi động service, phải vào qua dispatcher.
        try:
            servicemanager.Initialize()
            servicemanager.PrepareToHostSingle(BotasaurusService)
            servicemanager.StartServiceCtrlDispatcher()
        except win32service.error as details:
            import winerror
            if details.winerror == winerror.ERROR_FAILED_SERVICE_CONTROLLER_CONNECT:
                win32serviceutil.usage()
            else:
                raise
    else:
        # Có tham số (install/start/stop/remove/...) => admin đang thao tác CLI.
        win32serviceutil.HandleCommandLine(BotasaurusService)
