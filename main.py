import base64
import json
import os
import random
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask, jsonify, request
from jose import jwt


# config stuff
# if you gotta change keys/tokens just do it here and dont dig through the whole file like a maniac
class GameInfo:
    def __init__(self):
        self.TitleId: str = "BC3BB"
        self.SecretKey: str = "7GZSS55A16BU4KQMNYKUK31N4XXE5ECERBMD9I9NTT68CJRDAJ"
        self.ApiKey: str = "OC|1430614706811519|9b27d29c819ae6df19c81f192e915ce6"
        # webhook spots, leave blank if you dont want spam in discord
        self.PlayfabAuthenticationWebhook: str = "https://ptb.discord.com/api/webhooks/1584424084824133712/cIERqACdoY8JmpLwkk7DVn3vVh7wtAM5tpKC1Tl-Qrer-Hszu8rjxpPhFpubypBxk5bO"
        self.QuestsWebhook: str = "https://ptb.discord.com/api/webhooks/1584424084824133712/cIERqACdoY8JmpLwkk7DVn3vVh7wtAM5tpKC1Tl-Qrer-Hszu8rjxpPhFpubypBxk5bO"
        self.PhotonWebhook: str = "https://ptb.discord.com/api/webhooks/1584424084824133712/cIERqACdoY8JmpLwkk7DVn3vVh7wtAM5tpKC1Tl-Qrer-Hszu8rjxpPhFpubypBxk5bO"

    def get_auth_headers(self):
        # playfab wants this exact header setup, dont freestyle it
        return {"content-type": "application/json", "X-SecretKey": self.SecretKey}


settings = GameInfo()
app = Flask(__name__)

# global caches / state, yeah its ugly but it works so leave it alone
poll_shit = []
pending_nonces = {}
playfab_cache = {}
mute_cache = {}


# mothership keypair junk
# first run makes the files, after that we just load them and move on
PRIVATE_KEY_FILE = "mothership_private.pem"
PUBLIC_KEY_FILE = "mothership_public.pem"

if not os.path.exists(PRIVATE_KEY_FILE) or not os.path.exists(PUBLIC_KEY_FILE):
    private_key = ec.generate_private_key(ec.SECP256R1(), default_backend())
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    with open(PRIVATE_KEY_FILE, "wb") as f:
        f.write(private_bytes)

    public_key = private_key.public_key()
    public_bytes = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    with open(PUBLIC_KEY_FILE, "wb") as f:
        f.write(public_bytes)

with open(PRIVATE_KEY_FILE, "rb") as f:
    private_key_pem = f.read()
    MOTHERSHIP_SECRET = serialization.load_pem_private_key(private_key_pem, password=None, backend=default_backend())

# put your real package ids here, this placeholder is just here so it doesnt explode
ALLOWED_PACKAGE_IDS = ["com.yourgame.package"]


# helpers
def get_client_ip():
    # tries to grab the real ip if theres a proxy in front
    forwarded = request.environ.get("HTTP_X_FORWARDED_FOR")
    if not forwarded:
        return request.environ.get("REMOTE_ADDR")
    return forwarded.split(",")[0].strip()


def get_org_scoped_id(oculus_id):
    # checks meta graph for the org scoped id, returns None when it hates you
    try:
        res = requests.get(
            url=f"https://graph.oculus.com/{oculus_id}?access_token={settings.ApiKey}&fields=org_scoped_id",
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        if res.status_code == 200:
            return res.json().get("org_scoped_id")
    except Exception:
        pass
    return None


def get_is_nonce_valid(nonce, oculus_id):
    # nonce validation against meta, this is hit or miss depending on setup
    try:
        req = requests.post(
            url=f"https://graph.oculus.com/user_nonce_validate?nonce={nonce}&user_id={oculus_id}&access_token={settings.ApiKey}",
            headers={"content-type": "application/json"},
            timeout=10,
        )
        return req.json().get("is_valid")
    except Exception:
        return False


def return_function_json(data, funcname, funcparam={}):
    # generic cloudscript passthrough, used by the v2 endpoints below
    payload = data.get("FunctionParameter", {}) if isinstance(data, dict) else {}
    lineage = payload.get("CallerEntityProfile", {}).get("Lineage", {})
    user_id = lineage.get("TitlePlayerAccountId") or lineage.get("MasterPlayerAccountId")
    if not user_id:
        return jsonify({}), 400

    response = requests.post(
        url=f"https://{settings.TitleId}.playfabapi.com/Server/ExecuteCloudScript",
        json={
            "PlayFabId": user_id,
            "FunctionName": funcname,
            "FunctionParameter": funcparam,
        },
        headers=settings.get_auth_headers(),
    )

    if response.status_code == 200:
        return jsonify(response.json().get("data").get("FunctionResult")), response.status_code

    return jsonify({}), response.status_code


def pf(api_method, payload):
    # tiny playfab server api wrapper so i dont copy paste requests.post 100 times
    return requests.post(
        url=f"https://{settings.TitleId}.playfabapi.com/Server/{api_method}",
        json=payload,
        headers=settings.get_auth_headers(),
    )


def verify_session(playfab_id, session_ticket):
    # asks playfab if this session ticket actually belongs to this player
    if not playfab_id or not session_ticket:
        return False

    response = pf("AuthenticateSessionTicket", {"SessionTicket": session_ticket})
    if response.status_code != 200:
        return False

    authenticated_id = response.json().get("data", {}).get("UserInfo", {}).get("PlayFabId")
    return authenticated_id == playfab_id


def get_ud(playfab_id, keys=None):
    payload = {"PlayFabId": playfab_id}
    if keys is not None:
        payload["Keys"] = keys

    response = pf("GetUserData", payload)
    if response.status_code != 200:
        return {}

    return response.json().get("data", {}).get("Data", {})


def set_ud(playfab_id, data):
    if not isinstance(data, dict):
        return None
    return pf("UpdateUserData", {"PlayFabId": playfab_id, "Data": data})


def ud_json(data, key, default=None):
    # playfab stores values as strings sometimes so this pulls it out without whining
    if not isinstance(data, dict):
        return default

    entry = data.get(key)
    if isinstance(entry, dict):
        raw = entry.get("Value", default)
    else:
        raw = entry if entry is not None else default

    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return raw
    return raw


def discord_message(message):
    # dumps whatever into a webhook, hope nobody leaks this again lol
    payload = {"content": message}
    headers = {"Content-Type": "application/json"}
    requests.post(
        "https://discord.com/api/webhooks/1336908263958118431/J9G8OXELT71joiUeS0q-XcdzIZ8c6Iz71dp2ZLy0Zt0QL0U1ATQNHti1QOjP9_elqMV0",
        json=payload,
        headers=headers,
    )


def send_webhook(url, title, description, color=3447003, fields=None):
    # generic embed sender so the route code doesnt look like a crime scene
    if not url:
        return
    embed = {"title": title, "description": description, "color": color}
    if fields:
        embed["fields"] = fields
    try:
        requests.post(url, json={"embeds": [embed]}, timeout=5)
    except Exception as e:
        print(f"webhook failed: {e}")


# basic / title data routes
@app.route("/", methods=["GET", "POST"])
def TitleData():
    # giant motd blob, annoying to edit but this is what the game reads
    return jsonify(
        {
            "MOTD": "<color=red>WELCOME</color> <color=green>TO</color> <color=red>C</color><color=orange>H</color><color=yellow>R</color><color=green>I</color><color=blue>S</color><color=blue>T</color><color=purple>M</color><color=white>A</color><color=purple>S</color> <color=black>TAG</color>\n<color=red>DISCORD.GG/Flank101</color>\n<color=white>UPDATE IS XMAS 24</color>\n\n<color=red>CREDITS: BXT | TABLE</color>\n<color=white>OWNER IS VIPER AND DEFAULT</color>\n<color=blue>IF YOUR NAME IS GORILLA#### PLEASE CHANGE IT.</color>\n<color=red>Philippians 4:13 I can do all things through Christ who gives me \nstrength.</color>",
            "TOBDefCompTxt": "PLEASE SELECT A PACK TO TRY ON AND BUY",
            "TOBDefPurchaseBtnDefTxt": "SELECT A PACK",
            "TOBSafeCompTxt": "PURCHASE ITEMS IN YOUR CART AT THE CHECKOUT COUNTER",
            "TOBAlreadyOwnCompTxt": "YOU OWN THE BUNDLE ALREADY! THANK YOU!",
            "TOBAlreadyOwnPurchaseBtnTxt": "-",
            "BundleBoardSafeAccountSign": "DISCORD.GG/Flank101",
            "BundleBoardSign_SafeAccount": "DISCORD.GG/Flank101",
            "BundleBoardSign": "DISCORD.GG/Flank101",
            "BundleKioskButton": "ts doesnt exist anymore",
            "BundleKioskSign": "DISCORD.GG/Flank101",
            "BundleLargeSign": "DISCORD.GG/Flank101",
            "SeasonalStoreBoardSign": "DISCORD.GG/Flank101",
            "VStumpMOTD": "THERE HAS BEEN NEW MAPS IN VIRTUAL STUMP! (WHATEVER THE MAPS ARE HERE)",
            "VStumpDiscord": "DISCORD.GG/Flank101",
            "VStumpFeaturedMaps": "4623240,4602591,4409834,4540963",
            "AllowedClientVersions": "1.1.99",
            "ArenaForestSign": "^\nTO THE\nMAGMARENA!",
            "ArenaRulesSign": "RULES:\n\n+CAN'T RUN WITH THE BALL\n\n+CAN'T GRAB THE BALL WHEN IT'S THE OTHER TEAM'S COLOR\n\n+BALL COLOR CHANGES FOR A FEW SECONDS WHEN DROPPED\n\n+SCORE BY HOLDING THE BALL IN THE OTHER TEAM'S GOAL\n\n\nRESTARTING THE GAME:\n\nDROP THE BALL INTO THE START SLOT, THEN THE OTHER TEAM MUST PRESS START GAME",
            "AnnouncementData": {
                "ShowAnnouncement": "false",
                "AnnouncementID": "kID_Prelaunch",
                "AnnouncementTitle": "IMPORTANT NEWS",
                "Message": "We're working to make Gorilla Tag a better, more age-appropriate experience in our next update. To learn more, please check out our Discord.",
            },
            "UseLegacyIAP": "False",
            "CreditsData": '[{"Title":"DEV TEAM/OWNERS","Entries":["kerestellwest","lemming","anotheraxiom","electronicwall"]}]',
        }
    )


@app.route("/api/TitleData", methods=["POST", "GET"])
@app.route("/v1/title-data/client", methods=["POST", "GET"])
def title_data():
    # old hardcoded version, kept because something out there probably still calls it
    response = requests.post(
        url="https://titleidhere.playfabapi.com/Server/GetTitleData",
        headers={
            "content-type": "application/json",
            "X-SecretKey": "secretkeyhere",
        },
    )

    if response.status_code == 200:
        response_json = response.json()
        data = response_json.get("data", {}).get("Data", {})
        # this double json dance is dumb but it fixes escaping so just let it cook
        return jsonify(json.loads(json.dumps(data).replace("\\\\", "\\")))

    return jsonify({"error": "Failed to fetch data"}), response.status_code


@app.route("/api/4", methods=["POST", "GET"])
def titled_data():
    # same idea as above but actually uses settings like it should
    response = requests.post(
        url=f"https://{settings.TitleId}.playfabapi.com/Server/GetTitleData",
        headers=settings.get_auth_headers(),
    )

    if response.status_code == 200:
        response_json = response.json()
        data = response_json.get("data", {}).get("Data", {})
        return jsonify(json.loads(json.dumps(data).replace("\\\\", "\\")))

    return jsonify({"error": "Failed to fetch data"}), response.status_code


# auth / account stuff
@app.route("/api/PlayFabAuthentication", methods=["POST"])
def playfab_authentication():
    rjson = request.get_json(silent=True) or {}
    required_fields = ["CustomId", "Nonce", "AppId", "Platform", "OculusId"]
    missing_fields = [field for field in required_fields if not rjson.get(field)]

    if missing_fields:
        # missing fields = instant nope
        return (
            jsonify(
                {
                    "Message": f"Missing parameter(s): {', '.join(missing_fields)}",
                    "Error": f"BadRequest-No{missing_fields[0]}",
                }
            ),
            400,
        )

    if rjson.get("AppId") != settings.TitleId:
        return (
            jsonify(
                {
                    "Message": "Request sent for the wrong App ID",
                    "Error": "BadRequest-AppIdMismatch",
                }
            ),
            400,
        )

    if not rjson.get("CustomId").startswith(("OC", "PI")):
        # if prefix is weird we are not dealing with it
        return jsonify({"Message": "Bad request", "Error": "BadRequest-IncorrectPrefix"}), 400

    # optional org scoped check, only runs if api key is actually set
    oculus_id = rjson.get("OculusId")
    if settings.ApiKey:
        org_scoped_id = get_org_scoped_id(oculus_id)
        if not org_scoped_id:
            return jsonify({"Message": "Invalid Oculus ID", "Error": "BadRequest-InvalidOculusId"}), 400

    # log the payload to discord because why not
    try:
        discord_message(rjson)
    except Exception:
        pass

    url = f"https://{settings.TitleId}.playfabapi.com/Server/LoginWithServerCustomId"
    login_request = requests.post(
        url=url,
        json={
            "ServerCustomId": rjson.get("CustomId"),
            "CreateAccount": True,
        },
        headers=settings.get_auth_headers(),
    )

    if login_request.status_code == 200:
        data = login_request.json().get("data")
        session_ticket = data.get("SessionTicket")
        entity_token = data.get("EntityToken").get("EntityToken")
        playfab_id = data.get("PlayFabId")
        entity_type = data.get("EntityToken").get("Entity").get("Type")
        entity_id = data.get("EntityToken").get("Entity").get("Id")

        # force link it, dont argue with playfab it will win
        requests.post(
            url=f"https://{settings.TitleId}.playfabapi.com/Server/LinkServerCustomId",
            json={
                "ForceLink": True,
                "PlayFabId": playfab_id,
                "ServerCustomId": rjson.get("CustomId"),
            },
            headers=settings.get_auth_headers(),
        )

        # little webhook ping for successful auth, no emojis because were not doing that
        send_webhook(
            settings.PlayfabAuthenticationWebhook,
            "User authenticated",
            f"PlayFabId: {playfab_id}\nOculusId: {oculus_id}\nIP: {get_client_ip()}",
            color=3066993,
        )

        return (
            jsonify(
                {
                    "PlayFabId": playfab_id,
                    "SessionTicket": session_ticket,
                    "EntityToken": entity_token,
                    "EntityId": entity_id,
                    "EntityType": entity_type,
                }
            ),
            200,
        )

    # from here down is just ban/error spaghetti, touch carefully
    if login_request.status_code == 403:
        ban_info = login_request.json()
        if ban_info.get("errorCode") == 1002:
            ban_message = ban_info.get("errorMessage", "No ban message provided.")
            ban_details = ban_info.get("errorDetails", {})
            ban_expiration_key = next(iter(ban_details.keys()), None)
            ban_expiration_list = ban_details.get(ban_expiration_key, [])
            ban_expiration = ban_expiration_list[0] if len(ban_expiration_list) > 0 else "No expiration date provided."
            print(ban_info)
            return (
                jsonify(
                    {
                        "BanMessage": ban_expiration_key,
                        "BanExpirationTime": ban_expiration,
                    }
                ),
                403,
            )

        error_message = ban_info.get("errorMessage", "Forbidden without ban information.")
        return jsonify({"Error": "PlayFab Error", "Message": error_message}), 403

    error_info = login_request.json()
    error_message = error_info.get("errorMessage", "An error occurred.")
    return jsonify({"Error": "PlayFab Error", "Message": error_message}), login_request.status_code


@app.route("/api/CachePlayFabId", methods=["POST", "GET"])
def cache_playfab_id():
    # literally just says ok, easiest endpoint in this whole mess
    data = request.get_json(silent=True) or {}
    return jsonify(
        {
            "Message": "Success",
            "PlayFabId": data.get("PlayFabId"),
            "KidAccessToken": data.get("KidAccessToken"),
            "KidRefreshToken": data.get("KidRefreshToken"),
            "KidUrlBasePath": data.get("KidUrlBasePath"),
            "LocationCode": data.get("LocationCode"),
        }
    ), 200


@app.route("/api/GetAcceptedAgreements", methods=["POST", "GET"])
def GetAcceptedAgreements():
    # game asks for this so we give it the boring version numbers back
    return jsonify({"PrivacyPolicy": "1.1.28", "TOS": "11.05.22.2"}), 200


@app.route("/api/SubmitAcceptedAgreements", methods=["POST", "GET"])
def SubmitAcceptedAgreements():
    # same answer as above, dont overthink it
    return jsonify({"PrivacyPolicy": "1.1.28", "TOS": "11.05.22.2"}), 200


@app.route("/api/GetName", methods=["POST", "GET"])
@app.route("/api/v2/GetName", methods=["POST", "GET"])
def GetNameIg():
    # random gorilla name generator, peak creativity
    return jsonify({"result": f"GORILLA{random.randint(1000,9999)}"})


@app.route("/api/validate_user", methods=["POST"])
def validate_user():
    # checks custom id format and bans the obvious trash ones
    data = request.get_json(silent=True) or {}
    custom_id = data.get("custom_id")
    if not custom_id:
        return jsonify({"error": "Missing 'custom_id' in request."}), 400

    auth_response = requests.post(
        f"https://{settings.TitleId}.playfabapi.com/Client/LoginWithCustomID",
        json={"CustomId": custom_id, "CreateAccount": True, "TitleId": settings.TitleId},
    )
    if auth_response.status_code != 200:
        return jsonify({"error": "Failed to authenticate user."}), 500

    auth_data = auth_response.json()
    if "error" in auth_data:
        return jsonify({"error": auth_data["error"]}), 500

    user_id = auth_data["data"]["PlayFabId"]
    if not (custom_id.startswith("OCULUS") and custom_id[6:].isdigit()):
        ban_response = requests.post(
            f"https://{settings.TitleId}.playfabapi.com/Admin/BanUsers",
            headers={"X-SecretKey": settings.SecretKey},
            json={"Bans": [{"PlayFabId": user_id, "Reason": "Invalid ID format."}]},
        )
        if ban_response.status_code != 200:
            return jsonify({"error": "Failed to ban user."}), 500
        return jsonify({"message": "User banned for invalid ID."}), 200

    return jsonify({"message": "User validated successfully.", "PlayFabId": user_id}), 200


# moderation / names
# this list is nasty but needed, add more if people get creative
badNames = [
    "NIG", "NIIG", "KKK", "NIGA", "NAZI", "BIGNIG", "BLACKNIG", "NIGAH", "BANANANIG", "NIGIS", "GAYNIG",
    "FAG", "NIGGA", "NIGNIG", "NIGZILLA", "NIGG", "NIGABALLS", "NIGMON", "NIGNOG", "NIGSY", "NIGRE",
    "GORILLANIG", "NIGKEY", "GORNIGA", "DADDYNIGA", "NIGMON", "HITLER", "NIIG", "N1GGA", "N1GA", "NIGR",
    "N1GGA", "N1GA", "N199A", "KKKLORD", "KKKMEMBER", "KKKMAN", "KKKMASTER", "KKKLEADER", "STINKYJEW",
    "NIGAB", "NIGAMO", "NIBBA", "NIGLET", "NIGWERD", "NIGUH", "NIGK", "NIGWARD", "NIQQA", "NIGDIRT", "NI99",
    "MONKENIGA", "NIGAB", "NIGHA", "H1TLER", "HITL3R", "H1TL3R", "KKKOFFICIAL", "NIGBA11S", "SPIDERNIG",
    "NIGSLAVE", "NIGILA", "NIGBALL", "NIGILLA", "SPIDANIGA", "BLACKNIGA", "NIG2MONKE", "NIGMAN", "NIGATOES",
    "NIGMAN", "NIGWAD", "MYNIGA", "NIGTARD", "NIGTURD", "NIGWORD", "NIGLIT", "NIGMAN", "NIGLER", "NIGSBALL",
    "SANDNIG", "SNOWNIG", "NIGQA", "DIRTYNIG", "NIGAFUCK", "HITTLER", "NIGFART", "NIGBA", "N1GWARD", "NIGHKA",
    "LITTLENIG", "NIGAH", "NIGBOB", "MASTERNIG", "NIGBOT", "NIGVR", "WARNIG",
    "NIGGER", "NIGGGER", "NIGERZ", "FAGGOT", "NIGAR", "NIGUR", "NIGG3R", "N1GGER", "N1GG3R", "NIGER",
    "NIGKILL", "NIGASLAYER", "NIGERMON", "NI66ER", "GEORGEFL", "GEORGFL", "NIIGGE", "NIIGGR", "CHINK",
    "N1GUR", "N1GER", "NICKG", "NIKGU", "NIKGE", "N199GE", "GASJEW", "KILLJEW", "JEWSLAYER", "JEWSSUCK",
    "GASTHEJEW", "KIKE", "NIBBER", "NIGOR", "NIGCER", "FUCKBLACK", "NIQQER", "FUCKJEW", "NI99ER", "NATEHIG",
    "FUCKLGBT", "FVCKLGBT", "HATELGBT", "NIG5ER", "IHATEGAY", "IH8GAY", "IH8LGBT", "IH8JEW", "IH8BLACK",
    "NICGER", "NIGQER", "H8NIG", "NIG3ER", "NIG3R", "NIGHER", "IHATENIG", "MONKEYNIG", "NIGEATSKFC",
    "FUCKGAYS", "N199ER", "N1663R", "N1993R", "N166ER", "NIGHUR", "N1G3R", "N1GGGERR", "NIG4R", "NIGEER",
    "NIGYR", "NIGBIGGER", "NIGCKER", "NIGIR", "NIG33R", "KXK", "KKX", "XXK", "KXX", "NIGGER", "LEADEROFKKK",
    "IHATENIGGERS", "FUCKALLNIGGERS", "FUCKYOUNIGGA", "VIPERISASKID", "SKIDDEDGAME", "SKIDDER", "VIPERISANIG",
    "PICKCOTTON", "FUCKTHENIGGERS", "IHATEBLACKS", "NIGGERS", "NIGGR", "HAILHITLER",  # add more if needed lol
]


@app.route("/api/CheckForBadName", methods=["POST"])
def Check():
    # checks the name against the banned list, super basic but does the job
    body = request.get_json(silent=True) or {}
    name = (body.get("FunctionArgument", {}) or {}).get("name")

    if name in badNames:
        return jsonify({"result": 2}), 200

    return jsonify({"result": 0})


# friends / quests (ported from the other backend, session checked so randos cant poke it)
@app.route("/api/GetFriendsV2", methods=["POST"])
def get_friends_v2():
    data = request.get_json(silent=True) or {}
    pfid = data.get("PlayFabId") or data.get("playFabId")
    ticket = data.get("SessionTicket")

    if not pfid:
        return jsonify({"error": "missing PlayFabId"}), 400
    if not verify_session(pfid, ticket):
        return jsonify({"error": "invalid session"}), 401

    r = pf("GetFriendsList", {"PlayFabId": pfid})
    if r.status_code == 200:
        return jsonify({"result": True, "friends": r.json().get("data", {}).get("Friends", [])})
    return jsonify({"result": False, "friends": []})


@app.route("/api/RequestFriend", methods=["POST"])
def request_friend():
    data = request.get_json(silent=True) or {}
    pfid = data.get("PlayFabId")
    ticket = data.get("SessionTicket")
    friend = data.get("FriendPlayFabId")

    if not pfid or not friend:
        return jsonify({"error": "missing PlayFabId or FriendPlayFabId"}), 400
    if not verify_session(pfid, ticket):
        return jsonify({"error": "invalid session"}), 401
    if pfid == friend:
        return jsonify({"error": "cant friend yourself"}), 400

    r = pf("AddFriend", {"PlayFabId": pfid, "FriendPlayFabId": friend})
    if r.status_code == 200:
        return jsonify({"result": True, "message": "friend request sent"})
    return jsonify({"result": False, "message": r.json().get("errorMessage", "failed")})


@app.route("/api/RemoveFriend", methods=["POST"])
def remove_friend():
    data = request.get_json(silent=True) or {}
    pfid = data.get("PlayFabId")
    ticket = data.get("SessionTicket")
    friend = data.get("FriendPlayFabId")

    if not pfid or not friend:
        return jsonify({"error": "missing PlayFabId or FriendPlayFabId"}), 400
    if not verify_session(pfid, ticket):
        return jsonify({"error": "invalid session"}), 401

    r = pf("RemoveFriend", {"PlayFabId": pfid, "FriendPlayFabId": friend})
    if r.status_code == 200:
        return jsonify({"result": True, "message": "friend removed"})
    return jsonify({"result": False, "message": r.json().get("errorMessage", "failed")})


@app.route("/api/GetQuestStatus", methods=["POST"])
def get_quest_status():
    data = request.get_json(silent=True) or {}
    pfid = data.get("PlayFabId")
    ticket = data.get("SessionTicket")

    if not pfid:
        return jsonify({"error": "missing PlayFabId"}), 400
    if not verify_session(pfid, ticket):
        return jsonify({"error": "invalid session"}), 401

    ud = get_ud(pfid, ["QuestStatus", "ActiveQuests", "CompletedQuests"])
    return jsonify(
        {
            "result": True,
            "questStatus": ud_json(ud, "QuestStatus"),
            "activeQuests": ud_json(ud, "ActiveQuests", []),
            "completedQuests": ud_json(ud, "CompletedQuests", []),
        }
    )


@app.route("/api/SetQuestComplete", methods=["POST"])
def set_quest_complete():
    data = request.get_json(silent=True) or {}
    pfid = data.get("PlayFabId")
    ticket = data.get("SessionTicket")
    qid = data.get("QuestId")

    if not pfid or not qid:
        return jsonify({"error": "missing PlayFabId or QuestId"}), 400
    if not verify_session(pfid, ticket):
        return jsonify({"error": "invalid session"}), 401

    ud = get_ud(pfid, ["CompletedQuests", "ActiveQuests"])
    completed = ud_json(ud, "CompletedQuests", [])
    active = ud_json(ud, "ActiveQuests", [])

    if not isinstance(completed, list):
        completed = []
    if not isinstance(active, list):
        active = []

    if qid in completed:
        return jsonify({"result": True, "questId": qid, "completedQuests": completed})

    completed.append(qid)
    if qid in active:
        active.remove(qid)

    set_ud(pfid, {"CompletedQuests": json.dumps(completed), "ActiveQuests": json.dumps(active)})
    return jsonify({"result": True, "questId": qid, "completedQuests": completed})


# codes / iap / item stuff
@app.route("/api/ConsumeCodeItem", methods=["POST"])
def consume_code_item():
    rjson = request.get_json(silent=True) or {}
    code = rjson.get("itemGUID")
    playfab_id = rjson.get("playFabID")
    session_ticket = rjson.get("playFabSessionTicket")

    if not all([code, playfab_id, session_ticket]):
        return jsonify({"error": "Missing parameters"}), 400

    # put your raw github url here, format is code:Redeemed / code:AlreadyRedeemed
    # yeah this whole thing is held together with tape
    raw_url = ""
    response = requests.get(raw_url)

    if response.status_code != 200:
        return jsonify({"error": "GitHub fetch failed"}), 500

    lines = response.text.splitlines()
    codes = {split[0].strip(): split[1].strip() for line in lines if (split := line.split(":")) and len(split) == 2}

    if code not in codes:
        return jsonify({"result": "CodeInvalid"}), 404

    if codes[code] == "AlreadyRedeemed":
        return jsonify({"result": codes[code]}), 200

    # grants the items on playfab, change the item ids unless you like broken rewards
    grant_response = requests.post(
        f"https://{settings.TitleId}.playfabapi.com/Admin/GrantItemsToUsers",
        json={
            "ItemGrants": [
                {
                    "PlayFabId": playfab_id,
                    "ItemId": item_id,
                    "CatalogVersion": "DLC",
                }
                for item_id in ["dis da cosmetics", "anotehr cposmetic", "anotehr"]
            ]
        },
        headers=settings.get_auth_headers(),
    )

    if grant_response.status_code != 200:
        return (
            jsonify(
                {
                    "result": "PlayFabError",
                    "errorMessage": grant_response.json().get("errorMessage", "Grant failed"),
                }
            ),
            500,
        )

    # builds the "updated" content but doesnt actually push it anywhere rn, classic
    new_lines = [
        f"{split[0].strip()}:AlreadyRedeemed" if split[0].strip() == code else line.strip()
        for line in lines
        if (split := line.split(":")) and len(split) >= 2
    ]
    _updated_content = "\n".join(new_lines).strip()

    return jsonify({"result": "Success", "itemID": code, "playFabItemName": codes[code]}), 200


@app.route("/api/ConsumeOculusIAP", methods=["POST"])
def consumeoculus_iap():
    rjson = request.get_json(silent=True) or {}

    user_id = rjson.get("userID")
    nonce_thing = rjson.get("nonce")
    sku = rjson.get("sku")

    # oculus entitlement check, if this breaks blame meta not me
    response = requests.post(
        url=f"https://graph.oculus.com/consume_entitlement?nonce={nonce_thing}&user_id={user_id}&sku={sku}&access_token={settings.ApiKey}",
        headers={"content-type": "application/json"},
    )

    if response.json().get("success"):
        return jsonify({"result": True})

    return jsonify({"error": True})


# analytics / polls
@app.route("/api/64", methods=["POST"])
@app.route("/api/UploadGorillanalytics", methods=["POST"])
def Upload_Gorillanalytics():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Invalid data"}), 400

    function_result = data.get("FunctionResult", {})

    # webhook embed payload, ugly but discord likes it this way
    embed = {
        "title": "New Upload Data",
        "color": 5814783,
        "fields": [
            {"name": "Version", "value": function_result.get("version", "N/A"), "inline": True},
            {"name": "Upload Chance", "value": function_result.get("upload_chance", "N/A"), "inline": True},
            {"name": "Map", "value": function_result.get("map", "N/A"), "inline": True},
            {"name": "Mode", "value": function_result.get("mode", "N/A"), "inline": True},
            {"name": "Queue", "value": function_result.get("queue", "N/A"), "inline": True},
            {"name": "Player Count", "value": str(function_result.get("player_count", "N/A")), "inline": True},
            {
                "name": "Position",
                "value": f"({function_result.get('pos_x', 'N/A')}, {function_result.get('pos_y', 'N/A')}, {function_result.get('pos_z', 'N/A')})",
                "inline": False,
            },
            {
                "name": "Velocity",
                "value": f"({function_result.get('vel_x', 'N/A')}, {function_result.get('vel_y', 'N/A')}, {function_result.get('vel_z', 'N/A')})",
                "inline": False,
            },
            {"name": "Cosmetics Owned", "value": function_result.get("cosmetics_owned", "None"), "inline": False},
            {"name": "Cosmetics Worn", "value": function_result.get("cosmetics_worn", "None"), "inline": False},
        ],
    }

    payload = {"embeds": [embed]}
    headers = {"Content-Type": "application/json"}
    # no webhook url set by default, fill it in if you actually want this sent somewhere
    response = requests.post("", json=payload, headers=headers)

    if response.status_code == 204:
        return jsonify({"status": "Success"}), 200

    return jsonify({"error": "Failed to send embed", "response": response.text}), 500
