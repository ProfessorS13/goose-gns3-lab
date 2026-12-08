# Одиночное изменение, затем групповой останов и восстановление.
# Время измерения моделируется входным сценарием в формате MMS UTC Time.
at(1500, "kc-01", "kc01.commands", [command_start=true])
at(3000, "kc-01", "kc01.process", [pump1_suction_pressure.val=0.625, pump1_suction_pressure.t="6b0e40030012348a"])
at(6000, "kc-01", "kc01.commands", [command_start=false, command_stop=true])
at(6000, "kc-01", "kc01.process", [pump1_flow.val=0, pump1_flow.q=4, pump1_flow.t="6b0e400600abcd8a", pump2_flow.val=0, pump2_flow.q=64, pump2_flow.t="6b0e40060234568a", pump3_flow.val=0, pump3_flow.q=4096, pump3_flow.t="6b0e40060345678a"])
at(9000, "kc-01", "kc01.commands", [command_stop=false])
at(9000, "kc-01", "kc01.process", [pump1_flow.val=1200, pump1_flow.q=0, pump1_flow.t="6b0e40090000018a", pump2_flow.val=1200, pump2_flow.q=0, pump2_flow.t="6b0e40090000028a", pump3_flow.val=1200, pump3_flow.q=0, pump3_flow.t="6b0e40090000038a"])
