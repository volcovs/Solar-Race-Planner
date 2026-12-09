import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { routes } from "../app/routes";
import { ROUTE_FILE } from "../test/fixtures";
import { Chart as FakeChart } from "../test/echartsMock";
import { Map as FakeMap } from "../test/maplibreMock";

function respondWith(routeFile: unknown, ok = true, tilesOk = true) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url.endsWith("route.geojson")
        ? { ok, status: ok ? 200 : 404, json: async () => routeFile }
        : url.endsWith("/register") // the satellite layer's tile service
          ? { ok: tilesOk, status: tilesOk ? 200 : 503, json: async () => ({ searchid: "abc123" }) }
          : { ok: true, json: async () => ({ status: "ok", version: "0.1.0" }) },
    ),
  );
}

async function openMap() {
  render(<RouterProvider router={createMemoryRouter(routes, { initialEntries: ["/map"] })} />);
  await screen.findByText(/Start → End/); // route loaded and the map created
  const map = FakeMap.instances.at(-1)!;
  act(() => map.emit("style.load"));
  return { map };
}

/** The page with its timeline drawn from the mocked plan. */
async function openTimeline() {
  const { map } = await openMap();
  await screen.findByRole("img", { name: /along the route/ });
  return { map, chart: FakeChart.instances.at(-1)! };
}

const cursorCard = () => screen.queryByRole("region", { name: "At the cursor" });

beforeEach(() => {
  FakeMap.instances.length = 0;
  FakeChart.instances.length = 0;
  document.documentElement.dataset.theme = "light";
  respondWith(ROUTE_FILE);
});
afterEach(() => vi.unstubAllGlobals());

describe("MapPage", () => {
  it("draws the route with its stops on a light base map", async () => {
    const { map } = await openMap();

    expect(screen.getByRole("heading", { level: 1, name: "Route map" })).toBeInTheDocument();
    expect(screen.getByText(/· 1 control stop$/)).toBeInTheDocument();
    expect(map.options.style).toContain("positron");
    expect([...map.layers]).toEqual(["route-casing", "route-line", "stops-circle", "stops-label", "cursor"]);
  });

  it("keeps every piece of the route when zoomed out to the whole route", async () => {
    const { map } = await openMap();

    // Each 5 km piece is under a pixel there; with the default tolerance MapLibre would drop them all.
    expect(map.getSource("segments")?.spec).toMatchObject({ tolerance: 0 });
  });


  it("has a button that shows the whole route", async () => {
    const { map } = await openMap();
    const button = map.controls[0].onAdd(map).querySelector("button")!; // the fake zoom control isn't recorded

    expect(button).toHaveAccessibleName("Show the whole route");
    fireEvent.click(button);
    expect(map.fitBounds).toHaveBeenCalledWith(
      [
        [0, 0],
        [3, 0],
      ],
      expect.anything(),
    );
  });

  it("shows details of a clicked stretch and closes them", async () => {
    const { map } = await openMap();
    map.queryRenderedFeatures.mockReturnValue([{ id: 0 }]);

    act(() => map.emit("click", { point: { x: 10, y: 10 }, lngLat: { lng: 0.02, lat: 0 } }));

    expect(screen.getByRole("heading", { name: "km 0–5" })).toBeInTheDocument();
    expect(map.setFeatureState).toHaveBeenCalledWith({ source: "segments", id: 0 }, { selected: true });
    expect(screen.getByText("Middle")).toBeInTheDocument(); // next control stop

    fireEvent.click(screen.getByRole("button", { name: "Close details" }));
    expect(screen.queryByRole("region", { name: "Selected stretch" })).not.toBeInTheDocument();
  });

  it("still shows the route and stops when the base map can't load (offline)", async () => {
    render(<RouterProvider router={createMemoryRouter(routes, { initialEntries: ["/map"] })} />);
    await screen.findByText(/Start → End/);
    const map = FakeMap.instances.at(-1)!;

    act(() => map.emit("error")); // the style URL failed before it ever loaded
    expect(map.setStyle).toHaveBeenCalledWith(expect.objectContaining({ version: 8, sources: {} }), { diff: false });

    act(() => map.emit("style.load"));
    expect([...map.layers]).toEqual(["route-casing", "route-line", "stops-circle", "stops-label", "cursor"]);

    act(() => map.emit("error")); // later errors are single tiles: no second fallback
    expect(map.setStyle).toHaveBeenCalledTimes(1);
  });

  it("switches to the dark base map with the theme", async () => {
    const { map } = await openMap();

    act(() => {
      document.documentElement.dataset.theme = "dark";
    });

    await waitFor(() => expect(map.setStyle).toHaveBeenCalledWith(expect.stringContaining("/dark"), { diff: false }));
  });

  it("says so when the route can't be loaded", async () => {
    respondWith({}, false);
    render(<RouterProvider router={createMemoryRouter(routes, { initialEntries: ["/map"] })} />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the route (Route data: 404)");
  });

  describe("timeline", () => {
    it("draws battery, speed, sun and wind under the map", async () => {
      const { chart } = await openTimeline();

      expect(screen.getByRole("heading", { name: "Race timeline" })).toBeInTheDocument();
      // SoC band (floor + width), planned SoC, speed, irradiance, headwind, tailwind.
      expect(chart.option.series).toHaveLength(7);
      expect(cursorCard()).not.toBeInTheDocument();
    });

    it("follows the cursor on the map", async () => {
      const { map, chart } = await openTimeline();
      map.queryRenderedFeatures.mockReturnValue([{ id: 2 }]); // the stretch km 10–15

      act(() => map.emit("mousemove", { point: { x: 1, y: 1 }, lngLat: { lng: 0.11, lat: 0 } }));

      expect(cursorCard()).toHaveTextContent(/km 1[0-5]/);
      expect(chart.dispatchAction).toHaveBeenLastCalledWith(
        expect.objectContaining({ type: "updateAxisPointer", currTrigger: "mousemove" }),
        { silent: true },
      );

      act(() => map.emit("mouseout"));
      expect(cursorCard()).not.toBeInTheDocument();
      expect(chart.dispatchAction).toHaveBeenLastCalledWith({ type: "updateAxisPointer", currTrigger: "leave" }, { silent: true });
    });

    it("moves the dot on the map with the chart's cursor, and picks that stretch on click", async () => {
      const { map, chart } = await openTimeline();

      act(() => chart.emit("updateAxisPointer", { axesInfo: [{ axisDim: "x", value: 100 }] }));

      expect(cursorCard()).toHaveTextContent("km 100");
      expect(cursorCard()).toHaveTextContent("Middle in 50 km");
      const dot = map.sources.get("cursor")!.setData.mock.lastCall![0];
      expect(dot.features[0].geometry.type).toBe("Point");

      act(() => chart.zrHandlers.click.forEach((handler) => handler()));
      expect(screen.getByRole("heading", { name: "km 100–105" })).toBeInTheDocument();
    });

    it("shows the values where the route is tapped, and clears them on a tap beside it", async () => {
      const { map } = await openTimeline();

      map.queryRenderedFeatures.mockReturnValue([{ id: 2 }]);
      act(() => map.emit("click", { point: { x: 1, y: 1 }, lngLat: { lng: 0.11, lat: 0 } }));
      expect(cursorCard()).toHaveTextContent(/km 1[0-5]/);

      map.queryRenderedFeatures.mockReturnValue([]);
      act(() => map.emit("click", { point: { x: 1, y: 1 }, lngLat: { lng: 2, lat: 2 } }));
      expect(cursorCard()).not.toBeInTheDocument();
    });

    it("can be driven from the keyboard", async () => {
      const { chart } = await openTimeline();
      const timeline = screen.getByRole("img", { name: /along the route/ });

      fireEvent.keyDown(timeline, { key: "ArrowRight" });
      fireEvent.keyDown(timeline, { key: "ArrowRight" });
      expect(cursorCard()).toHaveTextContent("km 20");
      expect(chart.dispatchAction).toHaveBeenLastCalledWith(expect.objectContaining({ currTrigger: "mousemove" }), { silent: true });

      // Held keys repeat faster than the page re-renders; each press still builds on the last.
      act(() => {
        timeline.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true }));
        timeline.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
      });
      expect(cursorCard()).toHaveTextContent("km 324");

      fireEvent.keyDown(timeline, { key: "Escape" });
      expect(cursorCard()).not.toBeInTheDocument();
    });

    it("can be hidden to give the map the room", async () => {
      await openTimeline();

      fireEvent.click(screen.getByRole("button", { name: "Hide the timeline" }));

      expect(screen.getByRole("button", { name: "Show the timeline" })).toHaveAttribute("aria-expanded", "false");
      expect(screen.getByRole("img", { name: /along the route/, hidden: true })).not.toBeVisible();
    });
  });

  describe("satellite layer", () => {
    it("draws land cover under the route, with its legend and credit, until turned off", async () => {
      const { map } = await openMap();
      expect(screen.getByRole("radio", { name: "Off" })).toBeChecked();

      fireEvent.click(screen.getByRole("radio", { name: "Land cover" }));
      expect(await screen.findByText("Tree cover")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Land cover" })).toBeChecked();

      const { spec } = map.getSource("overlay") as { spec: { tiles: string[]; attribution: string } };
      expect(spec.tiles[0]).toContain("/mosaic/abc123/tiles/WebMercatorQuad/{z}/{x}/{y}?");
      expect(spec.attribution).toBe('<a href="https://esa-worldcover.org">© ESA WorldCover 2021 / Copernicus Sentinel data</a>');
      expect(map.before.overlay).toBe("route-casing");
      // Below the service's first zoom, the same tiles drawn smaller, around the route only.
      const overview = map.getSource("overlay-overview") as { spec: { tileSize: number; bounds: number[] } };
      expect(overview.spec.tileSize).toBe(32);
      expect(overview.spec.bounds).toHaveLength(4);

      fireEvent.click(screen.getByRole("radio", { name: "Off" }));
      await waitFor(() => expect(map.getLayer("overlay")).toBeUndefined());
      expect(map.getSource("overlay")).toBeUndefined();
      expect(map.getSource("overlay-overview")).toBeUndefined();
      expect(screen.queryByText("Tree cover")).not.toBeInTheDocument();
    });

    it("colours z0 by roughness class", async () => {
      await openMap();
      fireEvent.click(screen.getByRole("radio", { name: "Roughness z0" }));

      expect(await screen.findByText("0.8 m · trees, mangroves, built-up")).toBeInTheDocument();
    });

    it("says when the tiles can't be reached, and leaves the map as it was", async () => {
      respondWith(ROUTE_FILE, true, false);
      const { map } = await openMap();
      fireEvent.click(screen.getByRole("radio", { name: "Land cover" }));

      expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the layer (Land cover tiles: 503).");
      expect(map.getSource("overlay")).toBeUndefined();
    });
  });
});

/** Answers POST /assistant with `reply` (or fails), on top of the other stubbed responses; returns the questions sent. */
function answerWith(reply: unknown, ok = true) {
  const others = globalThis.fetch as unknown as (url: string, init?: RequestInit) => Promise<unknown>;
  const asked: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (!url.endsWith("/assistant")) return others(url, init);
      asked.push(JSON.parse(String(init?.body)).question);
      return { ok, status: ok ? 200 : 502, json: async () => reply };
    }),
  );
  return asked;
}

const REPLY = {
  answer: "At km 120 the plan drives 76.8 km/h; it is slowest past km 1,200.",
  mode: "offline",
  grounded: true,
  sample: true,
  note: "No GEMINI_API_KEY set: canned answers only.",
  tool_calls: [{ tool: "get_conditions_at_km", input: { km: 120 }, result: { sample: true, km: 120, planned_speed_kmh: 76.8 } }],
};

describe("MapPage assistant", () => {
  async function ask() {
    await openTimeline();
    fireEvent.click(screen.getByRole("button", { name: "Ask about the plan" }));
    fireEvent.click(screen.getByRole("button", { name: "Why slow down at km 1,200?" }));
    await screen.findByText(/the plan drives 76.8 km\/h/);
  }

  it("asks a demo question and shows the answer with the numbers used", async () => {
    const asked = answerWith(REPLY);

    await ask();

    expect(asked).toEqual(["Why slow down at km 1,200?"]);
    expect(screen.queryByText(/GEMINI_API_KEY/)).not.toBeInTheDocument(); // offline notes aren't shown
    expect(screen.queryByText("Canned answer")).not.toBeInTheDocument(); // no source labels under answers
    expect(screen.queryByText("Sample data")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Numbers used"));
    expect(screen.getByText("Conditions at km 120")).toBeInTheDocument();
    expect(screen.getByText("planned speed kmh")).toBeInTheDocument();
  });

  it("goes to a km in the answer on the map and the timeline", async () => {
    answerWith(REPLY);
    await ask();

    fireEvent.click(screen.getByRole("button", { name: "km 120" }));

    expect(screen.getByRole("region", { name: "At the cursor" })).toHaveTextContent("km 120");
    expect(screen.getByRole("region", { name: "Selected stretch" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "km 1,200" })); // past this route's finish
    expect(screen.getByRole("region", { name: "At the cursor" })).toHaveTextContent("km 334");
  });

  it("asks a typed question and says when the assistant can't be reached", async () => {
    const asked = answerWith({}, false);
    await openTimeline();
    fireEvent.click(screen.getByRole("button", { name: "Ask about the plan" }));

    fireEvent.change(screen.getByRole("textbox", { name: "Your question" }), { target: { value: "  What is the plan?  " } });
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("The assistant isn't reachable (/assistant: 502)");
    expect(asked).toEqual(["What is the plan?"]);
  });

  it("is on every page, and a km in an answer opens the map there", async () => {
    answerWith(REPLY);
    render(<RouterProvider router={createMemoryRouter(routes, { initialEntries: ["/"] })} />);
    fireEvent.click(await screen.findByRole("button", { name: "Ask about the plan" }));
    fireEvent.click(screen.getByRole("button", { name: "Why slow down at km 1,200?" }));

    fireEvent.click(await screen.findByRole("button", { name: "km 120" }));

    expect(await screen.findByRole("region", { name: "At the cursor" })).toHaveTextContent("km 120");
    expect(screen.getByRole("heading", { level: 1, name: "Route map" })).toBeInTheDocument();
  });

  it("keeps the conversation when closed and opened again", async () => {
    answerWith(REPLY);
    await ask();

    fireEvent.click(screen.getByRole("button", { name: "Close the assistant" }));
    fireEvent.click(screen.getByRole("button", { name: "Ask about the plan" }));

    expect(screen.getByText(/the plan drives 76.8 km\/h/)).toBeInTheDocument();
  });

  it("closes the panel and offers to open it again", async () => {
    await openMap();
    fireEvent.click(screen.getByRole("button", { name: "Ask about the plan" }));
    expect(screen.queryByRole("button", { name: "Ask about the plan" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Close the assistant" }));

    expect(screen.queryByRole("complementary", { name: "Ask about the plan" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask about the plan" })).toBeInTheDocument();
  });
});
