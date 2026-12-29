// The first import of main.ts. Do not load the logger, updater or secret store here.
import { app } from "electron";
import { mkdirSync } from "node:fs";
import path from "node:path";
import { DESKTOP_PROFILE, UPDATE_TEST_PRODUCT } from "./profile-names.ts";

const testing = process.env.KOMADIRECTOR_TEST === "1";
// The installed smoke and update tests pass a temporary Chromium profile on the command line.
// The environment override is only for unpackaged tests, as before.
const override = testing
  ? (!app.isPackaged && process.env.KOMADIRECTOR_USER_DATA_DIR) || app.commandLine.getSwitchValue("user-data-dir")
  : "";
if (override && !path.isAbsolute(override)) throw new Error("The test profile must be an absolute path");

const directory = app.isPackaged
  ? app.getName() === UPDATE_TEST_PRODUCT ? UPDATE_TEST_PRODUCT : DESKTOP_PROFILE
  : path.join("@komadirector", "shell-electron");
const profile = override || path.join(app.getPath("appData"), directory);

// Electron requires an existing directory. Never resolve userData before both paths are set.
mkdirSync(profile, { recursive: true });
app.setPath("userData", profile);
app.setPath("sessionData", profile);
