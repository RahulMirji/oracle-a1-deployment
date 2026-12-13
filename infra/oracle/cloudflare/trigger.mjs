// Small free-plan clock for the existing GitHub deployment workflow.
// Credentials are Worker Secrets. This service never receives OCI credentials.

export async function tick(env, request = fetch) {
  const base = `https://api.github.com/repos/${env.GITHUB_REPOSITORY}`;
  const headers = {
    Authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
    Accept: 'application/vnd.github+json',
    'Content-Type': 'application/json',
    'User-Agent': 'oracle-production-allocation',
    'X-GitHub-Api-Version': '2022-11-28',
  };
  async function api(path, options = {}) {
    const response = await request(`${base}${path}`, {
      ...options, headers, signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) throw new Error(`GitHub HTTP ${response.status}`);
    return response;
  }
  const path = '/actions/workflows/oracle-retry.yml';
  const workflow = await (await api(path)).json();
  if (workflow.state !== 'active') return { status: 'stopped' };
  const runs = await (await api(`${path}/runs?per_page=5`)).json();
  if (runs.workflow_runs.some(run => run.status !== 'completed')) return { status: 'busy' };
  await api(`${path}/dispatches`, {
    method: 'POST', body: JSON.stringify({ ref: 'main', inputs: { mode: 'run' } }),
  });
  return { status: 'dispatched' };
}

async function loggedTick(env) {
  try {
    const result = await tick(env);
    console.log(JSON.stringify({ time: new Date().toISOString(), ...result }));
    return Response.json(result);
  } catch {
    // Never log HTTP headers, API bodies, credentials, or repository identifiers.
    console.error(JSON.stringify({ status: 'trigger-error' }));
    return Response.json({ status: 'trigger-error' }, { status: 503 });
  }
}

export default {
  async fetch(request, env) {
    if (request.method !== 'POST' || new URL(request.url).pathname !== '/tick'
        || !env.TRIGGER_TOKEN
        || request.headers.get('Authorization') !== `Bearer ${env.TRIGGER_TOKEN}`) {
      return new Response('Not found', { status: 404 });
    }
    return loggedTick(env);
  },
  scheduled(_controller, env, context) {
    context.waitUntil(loggedTick(env));
  },
};
