# Security

KomaDirector is under development and has no released version. Only the newest commit on `main` gets repairs.

## Report a weakness

Report it in private: open the **Security** tab of this repository on GitHub and choose **Report a vulnerability**. Please do not describe it in a public issue, pull request or discussion.

Put into the report:

- the commit you used (or the version, if you have a build);
- your operating system, and the plugins and assistant agent involved;
- the steps that show the problem, what you expected and what happened;
- what somebody could do with it.

Never send real keys or tokens, private project files or artwork. Use made-up values and a small test project. Read log files before you attach them: they name your projects, and files written while diagnostic logging was on [may contain private data or credentials](docs/logging.md#diagnostic-mode).

## What to expect

The report is read and answered in private on GitHub when time allows. There is no promised time for an answer or a repair, and no reward.

## What counts as a weakness

Something that breaks a rule the app sets for itself, for example:

- **Local API:** the core listens on `127.0.0.1` only and asks for a token that is new at each launch. A web page or another computer that can use the API, or a request that works without the token, is a weakness.
- **Keys:** the Gemini key and the ComfyUI token that you enter in the app are stored encrypted, and do not belong in project files, settings, run records or logs. A process plugin gets one of them from the app only when its manifest lists the name in `secretEnv`. A plugin file in the plugins folder that a manifest there names is also loaded into the core and sees every key, unless its name starts with `_` or `.` (issue [#101](https://github.com/KomaDirectorDev/komadirector/issues/101)).
- **Assistant:** its app tools change a project only as the [permission mode](core/AGENTS.md#responsibilities) allows. Manual, the default, asks for every change unless you chose "Always allow" for that tool; Plan refuses every change. In the other modes some changes run without a question. No mode starts a job without asking on a plugin that the app counts as external. A way around these rules, or a change that differs from the one you approved, is a weakness.
- **Projects from others:** a workflow pack that comes with a project must not run before you confirm it on your computer, and a project must not be able to send your key to another address.

Some gaps are already in the open issues and need no new report, for example [#8](https://github.com/KomaDirectorDev/komadirector/issues/8), [#97](https://github.com/KomaDirectorDev/komadirector/issues/97), [#98](https://github.com/KomaDirectorDev/komadirector/issues/98), [#101](https://github.com/KomaDirectorDev/komadirector/issues/101), [#102](https://github.com/KomaDirectorDev/komadirector/issues/102), [#107](https://github.com/KomaDirectorDev/komadirector/issues/107), [#113](https://github.com/KomaDirectorDev/komadirector/issues/113) and [#125](https://github.com/KomaDirectorDev/komadirector/issues/125). A new way to break a rule is welcome.

## What does not count

- **What an installed plugin can do.** A plugin is a program with your own user rights, [not in a sandbox](docs/plugin-authoring.md#71-process-runner). It can read your files and use the network, and could look for keys in other places. A plugin that runs inside the core sees every key the core has. Whether it uses the network is its own statement, and the app does not notice when somebody else edits a workflow pack on a remote plugin's server. Install only plugins you trust.
- **What the assistant's agent does with its own tools.** The app decides about its own tools and passes the agent's other permission requests on to you, or refuses them; a request it lets through by mistake does count. What the agent runs with its own shell, file and web tools is [outside the app's control](docs/plan.md#3-non-functional-requirements). Use only agents you trust.
- **Data you send to a service.** Gemini, remote plugins and agents receive the inputs you give them.
- **Weaknesses in other programs,** such as ComfyUI or an agent. Report those to their makers. If KomaDirector uses such a program in an unsafe way, report that here.

If you are not sure, report it in private.
