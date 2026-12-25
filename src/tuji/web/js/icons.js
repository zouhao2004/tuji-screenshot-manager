const S = (body, viewBox = "0 0 24 24") =>
  `<svg viewBox="${viewBox}" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;

export const icons = {
  logo: `<svg viewBox="0 0 32 32" fill="none" aria-hidden="true"><rect x="7.5" y="5" width="16" height="21" rx="4.5" transform="rotate(-12 7.5 5)" fill="#0071E3" opacity="0.28"/><rect x="10" y="4" width="16" height="21" rx="4.5" transform="rotate(9 10 4)" fill="#0071E3" opacity="0.52"/><rect x="8" y="7" width="18" height="21" rx="4.8" fill="#0071E3"/><circle cx="14" cy="13" r="2" fill="#fff"/><path d="M11.5 23l4-5 3 3.5 2-2.2 2 3.7z" fill="#fff"/></svg>`,
  overview: S('<rect x="3.5" y="4" width="7" height="7" rx="1.8"/><rect x="13.5" y="4" width="7" height="7" rx="1.8"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.8"/>'),
  gallery: S('<rect x="3.5" y="4.5" width="17" height="15" rx="2.6"/><circle cx="9" cy="9.5" r="1.6"/><path d="M4 17l4.5-4.5 3.2 3.2 2.8-2.8L20 18"/>'),
  folder: S('<path d="M3.5 7.5c0-1.1.9-2 2-2h4l2 2h7c1.1 0 2 .9 2 2v8c0 1.1-.9 2-2 2h-13c-1.1 0-2-.9-2-2z"/>'),
  plus: S('<path d="M12 5.5v13M5.5 12h13"/>'),
  trash: S('<path d="M4.5 7h15M9.5 7V4.8c0-.5.4-.8.9-.8h3.2c.5 0 .9.3.9.8V7M7 7l.7 12c.05.8.7 1.5 1.5 1.5h5.6c.8 0 1.45-.7 1.5-1.5L17 7"/>'),
  edit: S('<path d="M4 20h4l11-11-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>'),
  settings: S('<circle cx="12" cy="12" r="3.2"/><path d="M19.4 13.5a7.5 7.5 0 0 0 .05-3l1.65-1.2-1.6-2.8-1.95.8a7.6 7.6 0 0 0-2.6-1.5L14.5 3.6h-5l-.4 2.2a7.6 7.6 0 0 0-2.6 1.5l-1.95-.8-1.6 2.8L4.65 10.5a7.5 7.5 0 0 0 .05 3l-1.65 1.2 1.6 2.8 1.95-.8a7.6 7.6 0 0 0 2.6 1.5l.4 2.2h5l.4-2.2a7.6 7.6 0 0 0 2.6-1.5l1.95.8 1.6-2.8z"/>'),
  sun: S('<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5 5l1.4 1.4M17.6 17.6L19 19M19 5l-1.4 1.4M6.4 17.6L5 19"/>'),
  moon: S('<path d="M20 14.5A8.2 8.2 0 0 1 9.5 4a8.2 8.2 0 1 0 10.5 10.5z"/>'),
  shield: S('<path d="M12 3.5l7 2.8v5.4c0 4.3-3 7.3-7 8.8-4-1.5-7-4.5-7-8.8V6.3z"/><path d="M9 12l2.1 2.1L15.2 10"/>'),
  refresh: S('<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3M19.5 4.5v4h-4"/>'),
  warning: S('<path d="M12 4L2.8 20h18.4z"/><path d="M12 9.5v4.5M12 17h.01"/>'),
  close: S('<path d="M6 6l12 12M18 6L6 18"/>'),
  scan: S('<path d="M4 8V5.5A1.5 1.5 0 0 1 5.5 4H8M16 4h2.5A1.5 1.5 0 0 1 20 5.5V8M20 16v2.5a1.5 1.5 0 0 1-1.5 1.5H16M8 20H5.5A1.5 1.5 0 0 1 4 18.5V16M3 12h18"/>'),
};

export function icon(name) {
  return icons[name] || "";
}
