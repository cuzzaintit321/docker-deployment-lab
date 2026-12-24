const el = (id) => document.getElementById(id);

async function request(path, body) {
  const options =
    body === undefined
      ? {}
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) {
    throw new Error(data.error || 'Service unavailable');
  }
  return data;
}

function setStatus(text, isHealthy) {
  const badge = el('health');
  badge.textContent = text;
  badge.classList.toggle('degraded', !isHealthy);
}

function renderItems(items) {
  const list = el('list');
  list.replaceChildren();
  if (!items.length) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = 'No checks yet. Add your first operational check above.';
    list.append(empty);
    return;
  }

  for (const item of items) {
    const card = document.createElement('article');
    card.className = 'item' + (item.status === 'resolved' ? ' resolved' : '');

    const info = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = item.title;

    const detail = document.createElement('p');
    detail.textContent = `#${item.id} · ${item.status} · ${item.created_at}`;

    info.append(title, detail);
    card.append(info);

    if (item.status === 'open') {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = 'Resolve';
      btn.setAttribute('aria-label', `Resolve check ${item.title}`);
      btn.onclick = async () => {
        btn.disabled = true;
        try {
          await request(`/api/checks/${item.id}/resolve`, {});
          await load();
        } catch (err) {
          el('error').textContent = err.message;
          btn.disabled = false;
        }
      };
      card.append(btn);
    }

    list.append(card);
  }
}

async function load() {
  const list = el('list');
  list.setAttribute('aria-busy', 'true');
  try {
    await request('/health/ready');
    setStatus('Database ready', true);
    const data = await request('/api/checks');
    renderItems(data.items);
    el('error').textContent = '';
  } catch (err) {
    setStatus('Service unavailable', false);
    el('error').textContent = `${err.message} — displayed records may be stale.`;
  } finally {
    list.setAttribute('aria-busy', 'false');
  }
}

el('form').onsubmit = async (event) => {
  event.preventDefault();
  const submitButton = el('submit-btn');
  submitButton.disabled = true;
  try {
    await request('/api/checks', { title: el('title').value });
    el('title').value = '';
    await load();
  } catch (err) {
    el('error').textContent = err.message;
  } finally {
    submitButton.disabled = false;
  }
};

el('refresh-btn').onclick = () => {
  load();
};

load();
