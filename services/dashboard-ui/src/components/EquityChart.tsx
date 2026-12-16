import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { EquityPoint } from "../types";
import { chartTooltipStyles } from "./chartTooltip";

const ACCENT = "#fad7d1";
const GRID = "rgba(250,215,209,0.15)";
const AXIS = "#a3a3a3";

export function EquityChart({ points }: { points: EquityPoint[] }) {
  if (!points.length) return null;
  // Seed at 0 so the curve starts from a flat baseline.
  const data = [
    { x: 0, pnl: 0 },
    ...points.map((p) => ({ x: p.index + 1, pnl: p.cumulative_pnl })),
  ];
  return (
    <div className="chart-wrap">
      <ResponsiveContainer width="100%" height={260}>
        <LineChart data={data} margin={{ top: 8, right: 16, bottom: 16, left: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke={GRID} />
          <XAxis
            dataKey="x"
            stroke={AXIS}
            tick={{ fontSize: 11 }}
            label={{ value: "trades with a result", position: "insideBottom", offset: -6, fill: AXIS }}
          />
          <YAxis stroke={AXIS} tick={{ fontSize: 11 }} />
          <Tooltip
            {...chartTooltipStyles}
            formatter={(v: number) => [`${v} USDC`, "profit so far"]}
          />
          <Line type="monotone" dataKey="pnl" stroke={ACCENT} strokeWidth={2} dot={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
