// Loaded before the app by native-dialogs.test.ts: an error box while the app is still starting.
import { dialog } from "electron";

dialog.showErrorBox("While starting", "before the app's first line");
