import { openuiChatLibrary } from '@openuidev/react-ui/genui-lib';
import { ProgressBar, FeatureGrid, FeatureItem, StepFlow, FlowStep, Timeline, TimelineItem, Checklist, ChecklistItem } from './vendor/display.mjs';
import { Diagram, DiagramNode, DiagramEdge, Tree, TreeItem } from './diagram.mjs';
/* What the team agents can draw in chat. The OpenUI chat catalog, less what has no use in a
   team conversation (forms and inputs: questions go through ask_user; editable tables; scatter, radar and radial
   charts; picture cards), plus the display blocks generated apps use and two diagrams. Smaller catalog, shorter prompt. */
const drop = ['Form', 'FormControl', 'Label', 'Input', 'TextArea', 'Select', 'SelectItem', 'DatePicker', 'Slider',
  'CheckBoxGroup', 'CheckBoxItem', 'RadioGroup', 'RadioItem', 'SwitchGroup', 'SwitchItem', 'Chips', 'ChipItem', 'OptionCards', 'OptionCard',
  'EditableTable', 'ScatterChart', 'ScatterSeries', 'Point', 'RadarChart', 'RadialChart', 'Carousel',
  'VisualCardBlock', 'VisualCardItem', 'CompositeCardBlock', 'CompositeCardItem', 'ImageTextLarge', 'MetricIndicatorWithStrikethrough',
  'SnippetCardBlock', 'SnippetCardItem', 'OverviewCardBlock', 'OverviewCardItem', 'ContextCardBlock', 'ContextCardItem',
  'Text', 'BoldText', 'IconText', 'ImageText', 'MetricIndicatorInline', 'Image', 'ImageBlock', 'ImageGallery', 'Accordion', 'AccordionItem'];
const card = component => ({ component, slots: ['Card'] });
export const library = openuiChatLibrary.extend({
  components: {
    remove: drop.filter(name => name in openuiChatLibrary.components),
    add: [...[ProgressBar, FeatureGrid, StepFlow, Timeline, Checklist, Diagram, Tree].map(card),
      FeatureItem, FlowStep, TimelineItem, ChecklistItem, DiagramNode, DiagramEdge, TreeItem],
  },
});

// Still drawn (views already in chat history use them) but no longer offered to agents: EntityList's two-column
// rows read flat, and a Table says the same more clearly. scripts/prompt.mjs leaves them out of the prompt.
export const notOffered = ['EntityList'];
export const promptLibrary = openuiChatLibrary.extend({
  components: {
    remove: [...drop, ...notOffered].filter(name => name in openuiChatLibrary.components),
    add: [...[ProgressBar, FeatureGrid, StepFlow, Timeline, Checklist, Diagram, Tree].map(card),
      FeatureItem, FlowStep, TimelineItem, ChecklistItem, DiagramNode, DiagramEdge, TreeItem],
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
  'Charts: put the unit in the label and scale large values. BarChart to compare, LineChart for a trend, PieChart for shares of a whole.',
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
