import React, {useState} from 'react';
import {defineComponent} from '@openuidev/react-lang';
import {openuiChatLibrary} from '@openuidev/react-ui/genui-lib';
import {z} from 'zod/v4';
/* Display blocks for chat answers, matching the components ChatGPT answers use: progress bars,
   icon feature grids, text with inline source chips, step flows, timelines, checklists and
   flashcards. They render the data the agent puts in the program and nothing else: no fetching,
   no writes. A checklist tick or a flipped card is local to the page and is not saved. */
const h = React.createElement;
const IconDef = openuiChatLibrary.components.Icon;
const tone = z.enum(['neutral', 'info', 'success', 'warning', 'danger']);
const own = item => (item && typeof item === 'object' && 'props' in item ? item.props : item) || {};
const list = value => (Array.isArray(value) ? value.map(own).filter(Boolean) : []);
const icon = ref => (ref && own(ref).name ? h('span', {className: 'zc-icon', 'aria-hidden': true}, h(IconDef.component, {props: own(ref)})) : null);
const web = value => {try {const url = new URL(value); return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url.href : undefined;} catch {return undefined;}};
const domain = value => {try {return new URL(value).hostname.replace(/^www\./, '');} catch {return String(value || '');}};
const clamp = (value, max) => Math.max(0, Math.min(1, max > 0 ? value / max : 0));

export const ProgressBar = defineComponent({
  name: 'ProgressBar',
  description: 'A labelled progress bar, e.g. 3 of 5 tasks done or 72% of budget used. value is out of max (default 100); caption replaces the default "value / max" text.',
  props: z.object({label: z.string(), value: z.number(), max: z.number().optional(), caption: z.string().optional(), variant: tone.optional()}),
  component: ({props}) => {
    const max = props.max ?? 100, share = clamp(Number(props.value) || 0, max);
    const caption = props.caption ?? (props.max == null ? `${Math.round(share * 100)}%` : `${props.value} / ${max}`);
    return h('div', {className: `zc-progress zc-tone-${props.variant || 'neutral'}`},
      h('div', {className: 'zc-progress-head'}, h('span', null, props.label), h('span', {className: 'zc-progress-caption'}, caption)),
      h('div', {className: 'zc-progress-track', role: 'progressbar', 'aria-label': props.label, 'aria-valuemin': 0, 'aria-valuemax': max, 'aria-valuenow': props.value},
        h('span', {style: {width: `${share * 100}%`}})));
  },
});

export const FeatureItem = defineComponent({
  name: 'FeatureItem',
  description: 'One cell of a FeatureGrid: an optional Icon, a short title and a one-line description.',
  props: z.object({title: z.string(), description: z.string().optional(), icon: IconDef.ref.optional()}),
  component: () => null,
});
export const FeatureGrid = defineComponent({
  name: 'FeatureGrid',
  description: 'A grid of short features, options or categories, each with an icon, title and one line of text (two or three columns; one column on phones).',
  props: z.object({items: z.array(FeatureItem.ref), columns: z.union([z.literal(2), z.literal(3)]).optional()}),
  component: ({props}) => h('div', {className: 'zc-features', style: {'--zc-cols': props.columns || 2}},
    list(props.items).map((item, index) => h('div', {className: 'zc-feature', key: index},
      icon(item.icon), h('strong', null, item.title), item.description && h('span', null, item.description)))),
});

export const SourceRef = defineComponent({
  name: 'SourceRef',
  description: 'A verified source for CitedText: a short label (publisher or site) and its URL.',
  props: z.object({label: z.string(), url: z.string()}),
  component: () => null,
});
export const CitedText = defineComponent({
  name: 'CitedText',
  description: 'A paragraph followed by small inline source chips, for statements backed by verified sources returned by the tools.',
  props: z.object({text: z.string(), sources: z.array(SourceRef.ref)}),
  component: ({props}) => h('p', {className: 'zc-cited'}, props.text, ' ',
    list(props.sources).map((source, index) => {
      const href = web(source.url);
      return href ? h('a', {key: index, className: 'zc-chip', href, target: '_blank', rel: 'noopener noreferrer', title: href}, source.label || domain(href)) : null;
    })),
});

export const FlowStep = defineComponent({
  name: 'FlowStep',
  description: 'One stage of a StepFlow: an optional Icon, a short title and one line of text.',
  props: z.object({title: z.string(), description: z.string().optional(), icon: IconDef.ref.optional()}),
  component: () => null,
});
export const StepFlow = defineComponent({
  name: 'StepFlow',
  description: 'A left-to-right flow of 2 to 6 stages joined by arrows (a pipeline or process at a glance). Use Steps for long instructions.',
  props: z.object({steps: z.array(FlowStep.ref)}),
  component: ({props}) => h('ol', {className: 'zc-flow'},
    list(props.steps).map((step, index) => h('li', {key: index},
      icon(step.icon), h('strong', null, step.title), step.description && h('span', null, step.description)))),
});

export const TimelineItem = defineComponent({
  name: 'TimelineItem',
  description: 'One dated entry of a Timeline. status marks it done, current or upcoming.',
  props: z.object({date: z.string(), title: z.string(), description: z.string().optional(), status: z.enum(['done', 'current', 'upcoming']).optional()}),
  component: () => null,
});
export const Timeline = defineComponent({
  name: 'Timeline',
  description: 'Dated events or a schedule in order, on a vertical line: history, milestones, a plan by date.',
  props: z.object({items: z.array(TimelineItem.ref)}),
  component: ({props}) => h('ol', {className: 'zc-timeline'},
    list(props.items).map((item, index) => h('li', {key: index, className: `zc-${item.status || 'upcoming'}`},
      h('time', null, item.date), h('strong', null, item.title), item.description && h('span', null, item.description)))),
});

export const ChecklistItem = defineComponent({
  name: 'ChecklistItem',
  description: 'One task of a Checklist; done marks it already complete; note is a short detail.',
  props: z.object({label: z.string(), done: z.boolean().optional(), note: z.string().optional()}),
  component: () => null,
});
export const Checklist = defineComponent({
  name: 'Checklist',
  description: 'A list of tasks the user can tick off, with a done counter and progress bar. Ticks stay on this screen only; they are not saved to any record.',
  props: z.object({title: z.string().optional(), items: z.array(ChecklistItem.ref)}),
  component: function ChecklistView({props}) {
    const items = list(props.items);
    const [ticked, setTicked] = useState({});
    const isDone = index => ticked[index] ?? !!items[index]?.done;
    const done = items.filter((_, index) => isDone(index)).length;
    return h('div', {className: 'zc-checklist'},
      h('div', {className: 'zc-checklist-head'}, h('strong', null, props.title || 'Checklist'), h('span', null, `${done} / ${items.length}`)),
      h('div', {className: 'zc-progress-track'}, h('span', {style: {width: `${clamp(done, items.length) * 100}%`}})),
      h('ul', null, items.map((item, index) => h('li', {key: index},
        h('label', null,
          h('input', {type: 'checkbox', checked: isDone(index), onChange: event => setTicked(state => ({...state, [index]: event.target.checked}))}),
          h('span', null, h('span', {className: 'zc-checklist-label'}, item.label), item.note && h('small', null, item.note)))))));
  },
});

export const Flashcard = defineComponent({
  name: 'Flashcard',
  description: 'One card of a Flashcards deck: a question or term on the front, the answer on the back.',
  props: z.object({front: z.string(), back: z.string()}),
  component: () => null,
});
export const Flashcards = defineComponent({
  name: 'Flashcards',
  description: 'A deck of study cards shown one at a time; the user flips a card to see the answer and moves between cards.',
  props: z.object({title: z.string().optional(), cards: z.array(Flashcard.ref)}),
  component: function FlashcardsView({props}) {
    const cards = list(props.cards);
    const [at, setAt] = useState(0), [flipped, setFlipped] = useState(false);
    if (!cards.length) return null;
    const index = Math.min(at, cards.length - 1), card = cards[index];
    const go = step => {setFlipped(false); setAt((index + step + cards.length) % cards.length);};
    return h('div', {className: 'zc-flashcards'},
      props.title && h('strong', {className: 'zc-flashcards-title'}, props.title),
      h('button', {type: 'button', className: `zc-flashcard${flipped ? ' zc-flipped' : ''}`, onClick: () => setFlipped(value => !value), 'aria-label': flipped ? 'Show question' : 'Show answer'},
        h('small', null, flipped ? 'Answer' : 'Question'), h('span', null, flipped ? card.back : card.front), h('em', null, flipped ? 'Tap to see the question' : 'Tap to see the answer')),
      h('div', {className: 'zc-flashcards-nav'},
        h('button', {type: 'button', onClick: () => go(-1), disabled: cards.length < 2}, 'Previous'),
        h('span', null, `${index + 1} / ${cards.length}`),
        h('button', {type: 'button', onClick: () => go(1), disabled: cards.length < 2}, 'Next')));
  },
});
