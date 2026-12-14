import React, { Component, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Renderer } from '@openuidev/react-lang';
import { ThemeProvider } from '@openuidev/react-ui';
import '@openuidev/react-ui/styles/index.css';
import katex from 'katex';
import 'katex/dist/katex.min.css';
import './zc.generated.css';
import './genui.css';
import { library } from './library.mjs';

/* OpenUI views inside the Agent Teams conversation, which are plain pages without React. The page calls
   TeamsGenUI.mount(element, program, handlers) for each ```openui-lang block that has finished streaming. Each view
   is its own small React root; the page keeps and moves the element, so a message that is redrawn keeps its view. */
const font = 'var(--sans, inherit)';
const tokens = {
  fontBody: font, fontHeading: font, fontLabel: font, fontNumbers: font, fontCode: 'var(--mono, ui-monospace, monospace)',
  background: 'var(--panel)', foreground: 'var(--panel)', popoverBackground: 'var(--panel)', sunk: 'var(--side)', sunkLight: 'var(--bubble)',
  elevated: 'var(--panel)', elevatedLight: 'var(--raise)', textNeutralPrimary: 'var(--ink)', textNeutralSecondary: 'var(--muted)',
  textNeutralTertiary: 'var(--muted)', textNeutralLink: 'var(--accent)', borderDefault: 'var(--line)', borderInteractive: 'var(--line-2)',
  interactiveAccentDefault: 'var(--accent)', interactiveAccentHover: 'var(--accent-2)', interactiveAccentPressed: 'var(--accent-2)',
  textAccentPrimary: 'var(--accent-ink)', chatUserResponseBg: 'var(--bubble)', chatUserResponseText: 'var(--ink)',
};
const charts = ['#d97757', '#5b8def', '#5cb87f', '#d9a441', '#a77bdb', '#4fb3bf'];
const palette = Object.fromEntries(['defaultChartPalette', 'barChartPalette', 'lineChartPalette', 'areaChartPalette', 'pieChartPalette', 'horizontalBarChartPalette', 'radarChartPalette', 'radialChartPalette'].map(k => [k, charts]));
const theme = { ...tokens, ...palette };
const mode = () => {
  const set = document.documentElement.dataset.theme;
  return set === 'dark' || set === 'light' ? set : (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
};

class Boundary extends Component {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch() { this.props.onFail(); }
  render() { return this.state.failed ? null : this.props.children; }
}

function View({ program, on }) {
  const [current, setMode] = useState(mode);
  React.useEffect(() => {
    const watch = new MutationObserver(() => setMode(mode()));
    watch.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    const media = matchMedia('(prefers-color-scheme: dark)'), change = () => setMode(mode());
    media.addEventListener('change', change);
    return () => { watch.disconnect(); media.removeEventListener('change', change); };
  }, []);
  const onAction = (event) => {
    if (event.type === 'continue_conversation') {
      const text = String(event.params?.message || event.humanFriendlyMessage || '').trim();
      if (text) on.ask?.(text);
    } else if (event.type === 'open_url') {
      try { const url = new URL(String(event.params?.url)); if (url.protocol === 'https:' || url.protocol === 'http:') window.open(url.href, '_blank', 'noopener,noreferrer'); } catch { /* not a link */ }
    }
  };
  const onParseResult = (result) => { if (result && !result.root) on.fail?.(); };
  return <ThemeProvider mode={current} lightTheme={theme} darkTheme={theme} cssSelector=".zg">
    <Boundary onFail={() => on.fail?.()}>
      <Renderer response={program} library={library} isStreaming={false} onAction={onAction} onParseResult={onParseResult} />
    </Boundary>
  </ThemeProvider>;
}

/** Draws program into element. on.ask(text) sends a follow-up; on.fail() means the program could not be drawn. */
function mount(element, program, on = {}) {
  element.classList.add('zg');
  const root = createRoot(element);
  root.render(<View program={program} on={on} />);
  return { unmount: () => root.unmount() };
}

/** Typesets the LaTeX in element's data-tex (display when data-display is set). Bad LaTeX stays as its source. */
function tex(element) {
  const source = element.dataset.tex || '';
  try {
    katex.render(source, element, { displayMode: element.dataset.display === '1', throwOnError: false, trust: false, strict: 'ignore', maxSize: 50, maxExpand: 500 });
  } catch {
    element.textContent = source;
  }
}
window.TeamsGenUI = { mount, tex };
export { mount, tex };
