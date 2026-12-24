import { Context } from '@deepseek-ai/cordis'
import Web from '@deepseek-ai/dsh-web'
import Tools from '@deepseek-ai/dsh-tools'
import * as Root from '@deepseek-ai/dsh-tool-registry-native'
import * as ToolWeb from '@deepseek-ai/dsh-tool-web'
import { DeepSeekFetchApiProvider } from '@deepseek-ai/dsh-web-deepseek-api'

// Real Cordis dispatch, provider, schema validation and rendering. Only the agent,
// prompt sink, credential and HTTP endpoint are stand-ins. No model is required.
export async function harness() {
  const agent = { id: 'offline', model: { current: () => undefined } }
  const ctx = new Context()
  ctx.provide('systemPrompt')
  ctx.provide('agents')
  ctx.set('systemPrompt', { tools() {}, section() {}, getSectionOrder() { return 1 } })
  ctx.set('agents', { list: () => [agent] })
  ctx.plugin(Tools)
  ctx.plugin(Root)
  ctx.plugin(Web, { fetchProvider: 'deepseek-fetch-api' })
  await new Promise(resolve => setImmediate(resolve))
  const endpoint = 'https://upstream.invalid/v1/tools/fetch'
  const credential = {
    kind: 'api-key', endpoint, headers: { authorization: 'Bearer offline-fixture' },
  }
  const provider = new DeepSeekFetchApiProvider(() => ({
    auth: { sources: [{ kind: 'api-key', resolve: async () => credential }] },
    guidance: { subject: 'Fetch', custom: false, plugin: 'web-deepseek-api',
      baseURLField: 'fetchBaseURL', apiKeyEnvField: 'fetchApiKeyEnv' },
  }))
  ctx.web.registerFetchProvider(provider)
  ctx.plugin(ToolWeb, { search: false })
  await new Promise(resolve => setImmediate(resolve))
  async function fetchPage(url, signal = new AbortController().signal) {
    const calls = [{ id: 'call1', name: 'web_fetch', arguments: JSON.stringify({ url }) }]
    const { results } = await ctx.tools.execute({ calls, agent, signal })
    return results[0].result
  }
  return { ctx, endpoint, fetchPage }
}
