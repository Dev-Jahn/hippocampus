// The hippo plugin's `$.state` contract (Claude Code mods), named by .claude-plugin/plugin.json
// as "types". Session state outlives a reload of the plugin's code; a module variable does not.

/** What a hippo:lane relay (hooks/lane.ts, DESIGN §3.6 "The model-less relay") cannot read back
 * from its lane's files: what it was asked to run and how far it got. */
export type HippoLaneRelay = {
  command: string // the agent's prompt
  description: string
  cwd?: string
  /** `launch`: nothing has run. `id`: the launch call is out. `grep`: the id grep is out.
   * `follow`: drawing the lane's items. `watch`: looping `hippo dispatch --watch`. */
  phase: 'launch' | 'id' | 'grep' | 'follow' | 'watch'
  out?: string // the background launch's output file, once its result named it
  id?: string // `dispatch:d…` or `batch:b…`, once the grep printed it
}

declare module 'claude-code' {
  interface PluginState {
    hippo: {
      /** The relays that have not replied yet, by agent id. */
      relays: Shaped<Record<string, HippoLaneRelay>>
    }
  }
}
