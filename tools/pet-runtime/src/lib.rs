//! Drive the bundled Arch-chan rig and stream its ordered meshes to WebGL.
use ayagami::core::{ArtMesh, Collection, Item, Model};
use ayagami::driver::{DrawNode, Driver};
use ayagami::file::ParsedModel;
use std::{cell::RefCell, io::Cursor};

const ARCH_CHAN: &[u8] = include_bytes!("../ArchChan.moc3");
const FLOATS_PER_VERTEX: usize = 5;
const FIELDS_PER_DRAW: usize = 6;

struct Pet {
    model: ParsedModel,
    driver: Driver<ParsedModel>,
    vertices: Vec<f32>,
    draws: Vec<u32>,
    spans: Vec<[u32; 2]>,
}

thread_local! {
    static PET: RefCell<Option<Pet>> = const { RefCell::new(None) };
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_init() -> bool {
    let Ok(model) = ParsedModel::load(&mut Cursor::new(ARCH_CHAN)) else {
        return false;
    };
    // The bundled rig uses one atlas, simple blending and at most one mask per mesh.
    let mut span_count = 0;
    for mesh in model.artmeshes() {
        if mesh.texture() != 0 || mesh.blend_config().simple().is_none()
            || mesh.clips().into_iter().count() > 1
        {
            return false;
        }
        span_count = span_count.max(mesh.uid() as usize + 1);
    }
    let Some(indices) = model.index_buffer() else {
        return false;
    };
    let vertices = Vec::with_capacity(indices.len() * FLOATS_PER_VERTEX);
    let draws = Vec::with_capacity(span_count * FIELDS_PER_DRAW);
    let driver = Driver::new(&model);
    PET.set(Some(Pet { model, driver, vertices, draws, spans: vec![[0; 2]; span_count] }));
    true
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_frame(
    look_x: f32,
    look_y: f32,
    eye_open: f32,
    breath: f32,
    delight: f32,
    hair: f32,
    speaking: f32,
) -> usize {
    PET.with_borrow_mut(|pet| {
        let Some(pet) = pet else {
            return 0;
        };

        let parameters = [
            ("ParamAngleX", look_x * 16.0),
            ("ParamAngleY", look_y * 11.0),
            ("ParamAngleZ", look_x * -4.0 + delight * 3.0),
            ("ParamEyeBallX", look_x * 0.64),
            ("ParamEyeBallY", look_y * 0.55),
            ("ParamEyeLOpen", eye_open),
            ("ParamEyeROpen", eye_open),
            ("ParamMouthForm", delight * 0.65),
            ("ParamMouthOpenY", f32::max(delight * 0.18, speaking)),
            ("ParamBodyAngleX", look_x * 4.0),
            ("ParamBreath", breath),
            ("Hair1", hair * 0.40),
            ("Hair2", hair * -0.33),
        ];
        for (id, value) in parameters {
            if pet.driver.set_param_by_id(id, value).is_err() {
                return 0;
            }
        }
        pet.driver.drive(&pet.model);

        let indices = pet.model.index_buffer().unwrap();
        let texcoords = pet.model.texcoord_buffer().unwrap();
        let nodes = pet.driver.draw_nodes(None).unwrap();
        pet.vertices.clear();
        pet.draws.clear();
        pet.spans.fill([0; 2]);
        for node in nodes {
            let DrawNode::ArtMesh(uid) = *node else {
                return 0;
            };
            let mesh = pet.model.artmeshes().get(uid).unwrap();
            let Some(drawn) = pet.driver.artmesh_state(uid) else {
                continue;
            };
            if !drawn.visual.visible {
                continue;
            }

            let range = mesh.index_range();
            let offset = mesh.texcoord_offset() as usize;
            pet.spans[uid as usize] = [(pet.vertices.len() / FLOATS_PER_VERTEX) as u32, range.end - range.start];
            for index in &indices[range.start as usize..range.end as usize] {
                let index = *index as usize;
                let point = drawn.vertices[index];
                let uv = texcoords[offset + index];
                pet.vertices.extend([point.x, point.y, uv.x, uv.y, drawn.visual.opacity]);
            }
        }
        for node in nodes {
            let DrawNode::ArtMesh(uid) = *node else { unreachable!() };
            let [first, count] = pet.spans[uid as usize];
            if count == 0 {
                continue;
            }
            let mesh = pet.model.artmeshes().get(uid).unwrap();
            let (mask_mode, mask_span) = match mesh.clips().into_iter().next() {
                // 1 and 2 select the mask and the inverted mask in the renderer.
                Some(mask) => (1 + u32::from(mesh.invert_mask()), pet.spans[mask.uid() as usize]),
                None => (0, [0; 2]),
            };
            pet.draws.extend([first, count, mask_span[0], mask_span[1], mask_mode, mesh.blend_config().simple().unwrap() as u32]);
        }
        pet.vertices.len()
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_vertices() -> *const f32 {
    PET.with_borrow(|pet| {
        pet.as_ref().map_or(std::ptr::null(), |pet| pet.vertices.as_ptr())
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_draws() -> *const u32 {
    PET.with_borrow(|pet| {
        pet.as_ref().map_or(std::ptr::null(), |pet| pet.draws.as_ptr())
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_draw_length() -> usize {
    PET.with_borrow(|pet| pet.as_ref().map_or(0, |pet| pet.draws.len()))
}
