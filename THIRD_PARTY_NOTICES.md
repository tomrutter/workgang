# Third-party notices

Workgang's own code is under the [MIT License](LICENSE).

## Python dependencies

Workgang doesn't bundle its Python dependencies; `pip` installs them separately, each under its own license:

| Package | License |
|---|---|
| [claude-agent-sdk](https://pypi.org/project/claude-agent-sdk/) | MIT for the SDK code. Its wheels include the Claude Code CLI, whose use is governed by [Anthropic's terms](https://code.claude.com/docs/en/agent-sdk/overview). |
| [starlette](https://www.starlette.io/) | BSD-3-Clause |
| [uvicorn](https://www.uvicorn.org/) | BSD-3-Clause |
| [pydantic](https://docs.pydantic.dev/) | MIT |
| [PyYAML](https://pyyaml.org/) | MIT |
| [segno](https://github.com/heuer/segno) | BSD-3-Clause |
| [pywinpty](https://github.com/andfoy/pywinpty) (Windows only) | MIT |

## Bundled web UI

Workgang's wheel includes the compiled web UI, which bundles these packages and their dependencies:

| Package | License |
|---|---|
| [React](https://react.dev/), React DOM | MIT |
| [@xyflow/react](https://reactflow.dev/) | MIT |
| [@dagrejs/dagre](https://github.com/dagrejs/dagre) | MIT |
| [xterm.js](https://xtermjs.org/) and its fit addon | MIT |
| [Mermaid](https://mermaid.js.org/) | MIT |
| [react-markdown](https://github.com/remarkjs/react-markdown), [remark-gfm](https://github.com/remarkjs/remark-gfm) | MIT |
| [Archivo and Archivo Narrow](https://github.com/Omnibus-Type/Archivo) fonts by Omnibus-Type, via [Fontsource](https://fontsource.org/) | [SIL Open Font License 1.1](https://openfontlicense.org/) |

Their transitive dependencies are under MIT (187 packages), ISC (34), BSD-3-Clause (6: d3-array, d3-ease, d3-path, d3-sankey, d3-shape, rw), Apache-2.0 (@chevrotain/types), MPL-2.0 or Apache-2.0 (DOMPurify, used here under Apache-2.0) and the Unlicense (robust-predicates). The full list, with each package's license text, is in `frontend/node_modules` after `npm ci`; `npx license-checker --production` in `frontend/` prints it.

The documentation site (`docs/`, built with [Zensical](https://zensical.org/)) also uses the Archivo and Archivo Narrow fonts under the SIL Open Font License 1.1.
