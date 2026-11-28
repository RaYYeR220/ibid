import { match, usePath } from "./router";
import { Landing } from "./pages/Landing";
import { Talk } from "./pages/Talk";
import { FamilyPage } from "./pages/Family";
import { StoryPage } from "./pages/Story";
import { ComputerPage } from "./pages/Computer";
import { Missing } from "./pages/Missing";

export function App() {
  const route = match(usePath());
  let page;
  switch (route.name) {
    case "landing":
      page = <Landing />;
      break;
    case "talk":
      page = <Talk />;
      break;
    case "family":
      page = <FamilyPage key={route.slug} slug={route.slug} />;
      break;
    case "story":
      page = <StoryPage key={route.id} id={route.id} />;
      break;
    case "computer":
      page = <ComputerPage />;
      break;
    default:
      page = <Missing />;
  }
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <div className="grain" aria-hidden="true" />
      {page}
    </>
  );
}
