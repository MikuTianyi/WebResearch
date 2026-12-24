"""Reviewed, opt-in examples for public JavaScript practice pages."""

from .broker import Recipe, Resource, Step

_QUOTES = "https://quotes.toscrape.com"
_JQUERY = Resource(
    _QUOTES + "/static/jquery.js",
    "script",
    "f16ab224bb962910558715c82f58c10c3ed20f153ddfaa199029f141b5b0255c",
)
_FILMS = "https://www.scrapethissite.com/pages/ajax-javascript/"
_LOAD = "https://the-internet.herokuapp.com"

RECIPES = {
    "delayed": Recipe(_QUOTES + "/js-delayed/", (_JQUERY,), (Step(".quote"),)),
    "scroll": Recipe(
        _QUOTES + "/scroll",
        (
            _JQUERY,
            Resource(
                _QUOTES + "/static/main.css",
                "style",
                "96031a019e640c3a19dbaa91e0729bbeb9bd30ba004eaf87a6fce9193862ab6b",
            ),
            *(
                Resource(
                    _QUOTES + "/api/quotes?page=" + str(i),
                    "json",
                    fields=(
                        "page",
                        "has_next",
                        "quotes.author.name",
                        "quotes.text",
                        "quotes.tags",
                    ),
                )
                for i in (1, 2)
            ),
        ),
        (Step(".quote", count=10), Step(".quote", "scroll", count=20)),
    ),
    "start": Recipe(
        _LOAD + "/dynamic_loading/2",
        (
            Resource(
                _LOAD + "/js/vendor/jquery-3.7.1.min.js",
                "script",
                "fc9a93dd241f6b045cbff0481cf4e1901becd0e12fb45166a8f17f95823f0b1a",
            ),
        ),
        (Step("#finish", "click", "#start button", "Start"),),
    ),
    "films": Recipe(
        _FILMS,
        (
            Resource(
                "https://ajax.googleapis.com/ajax/libs/jquery/1.11.3/jquery.min.js",
                "script",
                "aec3d419d50f05781a96f223e18289aeb52598b5db39be82a7b71dc67d6a7947",
            ),
            Resource(
                _FILMS + "?ajax=true&year=2015",
                "json",
                fields=("year", "title", "nominations", "awards", "best_picture"),
            ),
        ),
        (Step(".film-title", "click", "a.year-link", "2015", fragment="2015"),),
    ),
}
