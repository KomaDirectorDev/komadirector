// A process that ignores SIGTERM and never exits on its own, for `terminate` (unit/core-process.test.ts).
process.on("SIGTERM", () => {});
process.stdout.write("ready\n");
setInterval(() => {}, 1_000);
