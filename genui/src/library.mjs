import { openuiChatLibrary } from '@openuidev/react-ui/genui-lib';
import { ProgressBar, FeatureGrid, FeatureItem, CitedText, SourceRef, StepFlow, FlowStep, Timeline, TimelineItem, Checklist, ChecklistItem, Flashcards, Flashcard } from './vendor/display.mjs';
import { Diagram, DiagramNode, DiagramEdge, Tree, TreeItem } from './diagram.mjs';
/* What the team agents can draw in chat: the whole OpenUI chat catalog (cards, images, galleries, carousels,
   accordions, tabs, every chart, metrics, source cards), the display blocks ChatGPT-style answers use (progress,
   feature grids, cited text, step flows, timelines, checklists, flashcards) and two diagrams. Left out: form
   inputs and choice fields (a question goes through ask_user, where the answer is kept) and the editable table
   (an edit there would be saved nowhere). */
const drop = ['Form', 'FormControl', 'Label', 'Input', 'TextArea', 'Select', 'SelectItem', 'DatePicker', 'Slider',
  'CheckBoxGroup', 'CheckBoxItem', 'RadioGroup', 'RadioItem', 'SwitchGroup', 'SwitchItem', 'Chips', 'ChipItem', 'OptionCards', 'OptionCard',
  'EditableTable'];
const card = component => ({ component, slots: ['Card'] });
const blocks = [ProgressBar, FeatureGrid, CitedText, StepFlow, Timeline, Checklist, Flashcards, Diagram, Tree];
const parts = [FeatureItem, SourceRef, FlowStep, TimelineItem, ChecklistItem, Flashcard, DiagramNode, DiagramEdge, TreeItem];
export const library = openuiChatLibrary.extend({
  components: { remove: drop.filter(name => name in openuiChatLibrary.components), add: [...blocks.map(card), ...parts] },
});

// Still drawn (views already in chat history use them) but no longer offered to agents: EntityList's two-column
// rows read flat, and a Table says the same more clearly. scripts/prompt.mjs leaves them out of the prompt.
export const notOffered = ['EntityList'];
export const promptLibrary = openuiChatLibrary.extend({
  components: {
    remove: [...drop, ...notOffered].filter(name => name in openuiChatLibrary.components),
    add: [...blocks.map(card), ...parts],
  },
});

export const rules = [
  'Write normal markdown. Add ONE ```openui-lang block only when a view shows something better than prose: a diagram of how parts connect, a hierarchy, a comparison table, figures as a chart, a plan as Steps, status as tags or a progress bar, follow-up buttons. Short answers, plain facts and questions stay as text.',
  'The block is a program whose root is Card([...]). Keep it small: one Card, the few components the point needs. Text outside the block is shown as usual, before and after it.',
  'Diagram whenever parts depend on or feed each other: architecture, data flow, task or app dependencies, workflow blocks, who hands work to whom (boxes and arrows, e.g. browser -> API -> database). Prefer it to a list or prose for anything with arrows in it. Tree for hierarchies (entities and children, folders, record chains); StepFlow for a straight 2 to 6 stage pipeline; Steps for instructions; Timeline for dated events; charts for numbers.',
  'Table for any set of items with properties: records, statuses, comparisons, name and value pairs (layers, settings, members, tasks). Never a two-column list of label and value: that is a Table with two columns.',
  'Use only facts from this conversation, tool results and saved records. Never invent records, figures, ids, URLs or image links.',
  'Buttons only for follow-ups the user can send to you: Button("Run the tests", @ToAssistant("Run the tests")). Never a button for something you cannot do.',
  'Tag and Callout variants by meaning: success for done or approved, warning for pending, danger for failed or blocked, info otherwise.',
  'Table is column-oriented: Table([Col("Name", ["a", "b"]), Col("Rows", [12, 40])]); every column has the same number of plain values.',
  'Charts: put the unit in the label and scale large values. BarChart to compare, LineChart for a trend, AreaChart for a total over time, PieChart for shares of a whole, ScatterChart for a correlation, RadarChart to compare a few options on several scores.',
  'Headline figures as metrics (MetricIndicatorInline, OverviewCardBlock); several options or items to browse as cards (CompositeCardBlock, ContextCardBlock, SnippetCardBlock), in a Carousel when there are many; long optional detail in an Accordion; alternatives side by side in Tabs.',
  'Images (Image, ImageBlock, ImageGallery, ImageTextLarge, VisualCardBlock, ImageText) only with an image URL a tool returned in this conversation; never a made-up or guessed image link. No such URL: no image component.',
  'CitedText for statements backed by sources, each SourceRef a URL a tool returned; Flashcards only when the user asks to study or revise.',
  'Math in prose: $...$ inline, $$...$$ on its own lines for a display formula (LaTeX).',
  'FollowUpBlock, when used, is the last child of the Card, with 2 to 4 short follow-ups.',
];

export const examples = [
  `How the work flows between members:
\`\`\`openui-lang
root = Card([head, flow, note])
head = CardHeader("Vendor review", "Who hands what to whom")
flow = Diagram([n1, n2, n3, n4], [e1, e2, e3])
n1 = DiagramNode("res", "Market Researcher", "finds vendors")
n2 = DiagramNode("ana", "Risk Analyst", "scores each vendor")
n3 = DiagramNode("rec", "Vendors", "record set")
n4 = DiagramNode("rep", "Report Writer", "summary for the user", "info")
e1 = DiagramEdge("res", "rec", "adds rows")
e2 = DiagramEdge("ana", "rec", "updates scores")
e3 = DiagramEdge("rec", "rep")
note = TextContent("The report waits until every vendor has a score.")
\`\`\``,
  `A hierarchy, with status and next steps:
\`\`\`openui-lang
root = Card([tree, tags, next])
tree = Tree([t1, t2, t3, t4], "Findings")
t1 = TreeItem("Data protection", 0)
t2 = TreeItem("Consent records", 1, "3 gaps")
t3 = TreeItem("Retention", 1, "complete")
t4 = TreeItem("Vendor contracts", 0)
tags = TagBlock(["12 findings", "2 open"])
next = Buttons([Button("Draft the summary", @ToAssistant("Draft the summary"), "primary")])
\`\`\``,
];
