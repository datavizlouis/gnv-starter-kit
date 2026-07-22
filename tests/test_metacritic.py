import unittest

from scripts.sources.metacritic import parse_metacritic_response


def _composer_response(mustplay=False, with_user_score=True):
    components = [
        {
            "meta": {"componentName": "product"},
            "data": {
                "item": {
                    "title": "Portal 2",
                    "releaseDate": "2011-04-19",
                    "mustPlay": mustplay,
                    "description": "A puzzle game.",
                    "rating": "E10+",
                    "criticScoreSummary": {"score": 95, "reviewCount": 66},
                    "platforms": [{"name": "PC"}, {"name": "Xbox 360"}],
                    "genres": [{"name": "FPS"}],
                    "images": [
                        {"typeName": "cardImage", "bucketPath": "/provider/6/12/abc.jpg"},
                        {"typeName": "mainImage", "bucketPath": "/provider/6/12/main.jpg"},
                    ],
                    "production": {
                        "companies": [
                            {"typeName": "Developer", "name": "Valve"},
                            {"typeName": "Publisher", "name": "Electronic Arts"},
                            {"typeName": "Publisher", "name": "Valve"},
                        ]
                    },
                }
            },
        },
        {
            "meta": {"componentName": "critic-score-summary"},
            "data": {"item": {"score": 95, "reviewCount": 66}},
        },
    ]
    if with_user_score:
        components.append(
            {
                "meta": {"componentName": "user-score-summary"},
                "data": {"item": {"score": 8.9, "reviewCount": 3973}},
            }
        )
    return {"components": components}


class TestParseMetacriticResponse(unittest.TestCase):
    def test_basic_fields(self):
        result = parse_metacritic_response("portal-2", _composer_response())
        self.assertEqual(result["title"], "Portal 2")
        self.assertEqual(result["score_meta"], 95)
        self.assertEqual(result["n_critic_reviews"], 66)
        self.assertEqual(result["score_user"], 8.9)
        self.assertEqual(result["n_user_reviews"], 3973)
        self.assertEqual(result["mustplay"], 0)
        self.assertEqual(result["esrb"], "E10+")
        self.assertEqual(result["platforms"], "PC|Xbox 360")
        self.assertEqual(result["genres"], "FPS")
        self.assertEqual(result["url"], "https://www.metacritic.com/game/portal-2/")

    def test_mustplay_flag(self):
        result = parse_metacritic_response("portal-2", _composer_response(mustplay=True))
        self.assertEqual(result["mustplay"], 1)

    def test_prefers_main_image_over_card_image(self):
        result = parse_metacritic_response("portal-2", _composer_response())
        self.assertTrue(result["thumb_big"].endswith("/provider/6/12/main.jpg"))
        self.assertTrue(result["thumb_big"].startswith("https://www.metacritic.com/a/img/catalog"))

    def test_developer_and_publisher_split_and_deduped(self):
        result = parse_metacritic_response("portal-2", _composer_response())
        self.assertEqual(result["developer"], "Valve")
        self.assertEqual(result["publisher"], "Electronic Arts|Valve")

    def test_missing_user_score_component(self):
        result = parse_metacritic_response("portal-2", _composer_response(with_user_score=False))
        self.assertIsNone(result["score_user"])
        self.assertIsNone(result["n_user_reviews"])

    def test_not_found_returns_none(self):
        response = {
            "components": [
                {"status": 404, "meta": {"componentName": "product"}},
            ]
        }
        result = parse_metacritic_response("nonexistent-game", response)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
