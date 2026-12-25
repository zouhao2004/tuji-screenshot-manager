const toastRoot = document.getElementById("toast-root");
const modalRoot = document.getElementById("modal-root");

export function showToast(text) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = text;
  toastRoot.appendChild(el);
  while (toastRoot.children.length > 3) toastRoot.firstChild.remove();
  setTimeout(() => el.remove(), 3800);
}

export function openModal({ title, contentEl, buttons = [{ label: "关闭" }], wide = false }) {
  const backdrop = document.createElement("div");
  backdrop.className = "modal-backdrop";
  const card = document.createElement("div");
  card.className = wide ? "modal-card wide" : "modal-card";
  card.setAttribute("role", "dialog");
  card.setAttribute("aria-modal", "true");

  const h = document.createElement("h2");
  h.textContent = title;
  card.appendChild(h);
  if (contentEl) card.appendChild(contentEl);

  const actions = document.createElement("div");
  actions.className = "modal-actions";
  const handle = { close: () => finish() };

  const finish = () => {
    document.removeEventListener("keydown", onKey, true);
    backdrop.remove();
  };
  const onKey = (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      finish();
    }
  };
  document.addEventListener("keydown", onKey, true);
  backdrop.addEventListener("mousedown", (e) => {
    if (e.target === backdrop) finish();
  });

  for (const b of buttons) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = b.style === "primary" ? "btn btn-primary" : b.style === "danger" ? "btn btn-danger" : "btn btn-secondary";
    btn.textContent = b.label;
    if (b.id) btn.id = b.id;
    btn.onclick = async () => {
      if (!b.onClick) {
        handle.close();
        return;
      }
      const res = await b.onClick(card, handle);
      if (res !== false && b.closeOnClick !== false) handle.close();
    };
    actions.appendChild(btn);
  }
  card.appendChild(actions);
  backdrop.appendChild(card);
  modalRoot.appendChild(backdrop);

  const firstPrimary = actions.querySelector(".btn-primary");
  setTimeout(() => (firstPrimary || card.querySelector("input, select, button"))?.focus(), 10);
  return handle;
}

export function confirmDialog({ title, message, confirmLabel = "确认", danger = false }) {
  return new Promise((resolve) => {
    const p = document.createElement("p");
    p.textContent = message;
    openModal({
      title,
      contentEl: p,
      buttons: [
        { label: "取消", onClick: () => resolve(false) },
        { label: confirmLabel, style: danger ? "danger" : "primary", onClick: () => resolve(true) },
      ],
    });
    const observer = new MutationObserver(() => {
      if (!modalRoot.contains(p)) {
        observer.disconnect();
        resolve(false); // 通过 Esc 或遮罩关闭视为取消
      }
    });
    observer.observe(modalRoot, { childList: true, subtree: true });
  });
}
