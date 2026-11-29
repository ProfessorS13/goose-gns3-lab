# Время задаётся в миллисекундах от начала сценария.
at(0, "kc-01", "kc01.commands", [command_1=true])
at(0, "uso-02", "uso02.status", [status_1=true])
at(2000, "kc-01", "kc01.commands", [command_1=false])
at(2000, "uso-02", "uso02.status", [status_1=false])
