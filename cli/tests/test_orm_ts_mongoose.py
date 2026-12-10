"""Mongoose calls as MongoDB commands: the statement form the reader and the MongoDB engine share. Synthetic fixture."""

import json

import pytest

from codecop.discover import discover

MODEL = """
import mongoose, { Schema } from 'mongoose';
const ItemSchema = new Schema({
  owner: { type: Schema.Types.ObjectId, ref: 'Person', index: true },
  status: { type: String, enum: ['open', 'done'] },
  tags: [String],
}, { timestamps: true });
const OWNER_KEY = { owner: 1 };
ItemSchema.index({ ...OWNER_KEY, createdAt: -1 });
ItemSchema.index({ createdAt: 1 }, { expireAfterSeconds: 60 * 60, partialFilterExpression: { status: 'done' } });
export const Item = mongoose.model('Item', ItemSchema);
"""
PERSON = """
const mongoose = require('mongoose');
const s = new mongoose.Schema({ name: String, email: { type: String, unique: true } }, { collection: 'people_x' });
module.exports = mongoose.models.Person || mongoose.model('Person', s);
"""

# (function body, the command its one call sends; a populate adds a second row under the same name)
ROWS = {
    "find_chain": ("return Item.find({ owner: id }).sort({ createdAt: -1, status: 1 }).skip(10).limit(5).select('status -tags').lean();",
                   {"find": "items", "filter": {"owner": "«id»"}, "sort": {"createdAt": -1, "status": 1}, "skip": 10,
                    "limit": 5, "projection": {"status": 1, "tags": 0}}),
    "find_one_options": ("return Item.findOne({ owner: id }, { status: 1 }, { sort: { createdAt: 1 } });",
                         {"find": "items", "filter": {"owner": "«id»"}, "projection": {"status": 1},
                          "sort": {"createdAt": 1}, "limit": 1}),
    "by_id_other_file": ("return Person.findById(id);",
                         {"find": "people_x", "filter": {"_id": "«id»"}, "limit": 1}),
    "optional_part": ("const q = { owner: id }; if (s) q.status = s; return Item.find(q);",
                      {"find": "items", "filter": {"owner": "«id»", "«optional»": {"status": "«s»"}}}),
    "count": ("return Item.countDocuments({ status: 'open', tags: { $in: ['a', 'b'] } });",
              {"aggregate": "items", "pipeline": [{"$match": {"status": "open", "tags": {"$in": ["a", "b"]}}},
                                                  {"$group": {"_id": None, "n": {"$sum": 1}}}], "cursor": {}}),
    "aggregate": ("return Item.aggregate([{ $match: { owner: id } }, { $group: { _id: '$status', n: { $sum: 1 } } }]);",
                  {"aggregate": "items", "pipeline": [{"$match": {"owner": "«id»"}}, {"$group": {"_id": "$status", "n": {"$sum": 1}}}],
                   "cursor": {}}),
    "upsert": ("return Item.updateOne({ owner: id }, { status: 'done', $inc: { n: 1 } }, { upsert: true });",
               {"update": "items", "updates": [{"q": {"owner": "«id»"}, "u": {"$set": {"status": "done"}, "$inc": {"n": 1}},
                                                "upsert": True, "multi": False}]}),
    "find_and_modify": ("return Item.findByIdAndUpdate(id, { $set: { status: 'open' } }, { new: true });",
                        {"findAndModify": "items", "query": {"_id": "«id»"}, "update": {"$set": {"status": "open"}},
                         "upsert": False, "new": True}),
    "delete_many": ("return Item.deleteMany({ status: 'done' });",
                    {"delete": "items", "deletes": [{"q": {"status": "done"}, "limit": 0}]}),
    "create": ("return Item.create({ owner: id, status: 'open' });",
               {"insert": "items", "documents": [{"owner": "«id»", "status": "open"}]}),
    "populate": ("return Item.find({ status: 'open' }).populate('owner', 'name');",
                 {"find": "people_x", "filter": {"_id": {"$in": "«owner of the results»"}}, "projection": {"name": 1}}),
    # the plain driver: options in its places, a cursor chain, an update as written, a collection name from a constant
    "driver_find": ("return db.collection(ORDERS).find({ owner: id }, { sort: { at: -1 }, limit: 5, projection: { a: 1 } }).toArray();",
                    {"find": "orders_x", "filter": {"owner": "«id»"}, "sort": {"at": -1}, "limit": 5, "projection": {"a": 1}}),
    "driver_cursor": ("const c = db.collection('orders_x'); return c.find({ owner: id }).sort({ at: -1 }).skip(2).project({ a: 1 }).toArray();",
                      {"find": "orders_x", "filter": {"owner": "«id»"}, "sort": {"at": -1}, "skip": 2, "projection": {"a": 1}}),
    "driver_upsert": ("return db.collection(ORDERS).updateOne({ _id: id }, { $set: { s: 'x' } }, { upsert: true });",
                      {"update": "orders_x", "updates": [{"q": {"_id": "«id»"}, "u": {"$set": {"s": "x"}}, "upsert": True, "multi": False}]}),
    "driver_insert_one": ("return db.collection(ORDERS).insertOne({ owner: id });",
                          {"insert": "orders_x", "documents": [{"owner": "«id»"}]}),
}
# NestJS: a decorated schema class, a model injected by name (a class method: the row's name is the method's)
NEST = """
import { Prop, Schema, SchemaFactory, InjectModel, MongooseModule } from '@nestjs/mongoose';
import { Model, Types } from 'mongoose';
@Schema({ collection: 'things_x', timestamps: true })
export class Thing {
  @Prop({ required: true, index: true }) name: string;
  @Prop({ type: Types.ObjectId, ref: 'Person' }) owner: Types.ObjectId;
  @Prop() seenAt?: Date;
}
export const ThingSchema = SchemaFactory.createForClass(Thing);
ThingSchema.index({ owner: 1, seenAt: -1 });
export const feature = MongooseModule.forFeature([{ name: Thing.name, schema: ThingSchema }]);
export class ThingService {
  constructor(@InjectModel(Thing.name) private readonly things: Model<Thing>) {}
  async injected_model(id: string) { return this.things.find({ owner: id }).sort({ seenAt: -1 }); }
}
"""
CLASS_ROWS = {"injected_model": (None, {"find": "things_x", "filter": {"owner": "«id»"}, "sort": {"seenAt": -1}})}


@pytest.fixture(scope="module")
def inventory(tmp_path_factory):
    root = tmp_path_factory.mktemp("mongoose")
    (root / "package.json").write_text('{"name": "x", "dependencies": {"mongoose": "^8.0.0"}}')
    (root / "models").mkdir()
    (root / "models" / "Item.ts").write_text(MODEL)
    (root / "models" / "person.js").write_text(PERSON)
    (root / "models" / "thing.ts").write_text(NEST)
    body = "import { Item } from './models/Item';\nconst Person = require('./models/person');\nconst ORDERS = 'orders_x';\n"
    body += "".join(f"export async function {name}(id: string, s?: string) {{ {code} }}\n" for name, (code, _) in ROWS.items())
    (root / "svc.ts").write_text(body)
    return discover(root)


@pytest.mark.parametrize("name", list(ROWS) + list(CLASS_ROWS))
def test_call_to_command(inventory, name):
    sites = [c for c in inventory["call_sites"] if c["symbol"].split(".")[-1] == name]
    want = {**ROWS, **CLASS_ROWS}[name][1]
    got = [c for c in sites if json.loads(c["sql"]) == want]
    assert got, [c["sql"] for c in sites]
    site = got[0]
    assert (site["engine"], site["parse_ok"], site["tables"]) == ("mongodb", True, [site["orm"]["model_or_table"]])
    assert list(json.loads(site["sql"])) == sorted(want)        # the command's keys sorted, inner objects as written


def test_collections_and_declared_indexes(inventory):
    tables = {t["name"]: t for t in inventory["tables"]}
    items = tables["items"]
    keys = {i["name"]: i for i in items["indexes"]}
    assert set(keys) == {"_id_", "owner_1", "owner_1_createdAt_-1", "createdAt_1"}
    assert keys["owner_1_createdAt_-1"]["desc"] == ["createdAt"]
    assert keys["createdAt_1"]["ttl_seconds"] == 3600 and json.loads(keys["createdAt_1"]["where"]) == {"status": "done"}
    assert {"name": "owner", "type": "ObjectId", "ref": "people_x"} in items["columns"]
    assert {"name": "tags[]", "type": "String"} in items["columns"]
    assert any(i["columns"] == ["email"] and i["unique"] for i in tables["people_x"]["indexes"])
    things = tables["things_x"]          # NestJS: @Prop fields (option type, else the TypeScript type) and indexes
    assert {"name": "owner", "type": "ObjectId", "ref": "people_x"} in things["columns"]
    assert {"name": "seenAt", "type": "Date"} in things["columns"]
    assert {i["name"] for i in things["indexes"]} == {"_id_", "name_1", "owner_1_seenAt_-1"}
