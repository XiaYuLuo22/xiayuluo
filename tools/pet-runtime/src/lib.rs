//! Drive the bundled Live2D model and emit ordered textured triangles for the desktop pet.
use ayagami::core::{ArtMesh, Collection, Model};
use ayagami::driver::{DrawNode, Driver};
use ayagami::file::ParsedModel;
use std::{cell::RefCell, io::Cursor};

const WANKO: &[u8] = include_bytes!("../Wanko.moc3");
const FLOATS_PER_VERTEX: usize = 5;

struct Pet {
    model: ParsedModel,
    driver: Driver<ParsedModel>,
    frame: Vec<f32>,
}

thread_local! {
    static PET: RefCell<Option<Pet>> = const { RefCell::new(None) };
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_init() -> bool {
    let Ok(model) = ParsedModel::load(&mut Cursor::new(WANKO)) else {
        return false;
    };
    // Wanko uses one texture and ordinary source-over compositing without masks.
    if model
        .artmeshes()
        .into_iter()
        .any(|mesh| mesh.texture() != 0 || mesh.clips().into_iter().next().is_some())
    {
        return false;
    }
    let Some(indices) = model.index_buffer() else {
        return false;
    };
    let frame = Vec::with_capacity(indices.len() * FLOATS_PER_VERTEX);
    let driver = Driver::new(&model);
    PET.set(Some(Pet { model, driver, frame }));
    true
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_frame(
    look_x: f32,
    look_y: f32,
    eye_open: f32,
    breath: f32,
    delight: f32,
    bob: f32,
) -> usize {
    PET.with_borrow_mut(|pet| {
        let Some(pet) = pet else {
            return 0;
        };

        let parameters = [
            ("PARAM_ANGLE_X", look_x * 13.0),
            ("PARAM_ANGLE_Y", look_y * 9.0),
            ("PARAM_ANGLE_Z", look_x * -3.0 + bob * 4.0),
            ("PARAM_EYE_L_OPEN", eye_open),
            ("PARAM_EYE_R_OPEN", eye_open),
            ("PARAM_MOUTH_FORM", delight),
            ("PARAM_MOUTH_OPEN_Y", delight * 0.76),
            ("PARAM_TERE", delight * 0.64),
            ("PARAM_BREATH", breath),
            ("PARAM_BASE_Y", bob * 7.0),
        ];
        for (id, value) in parameters {
            if pet.driver.set_param_by_id(id, value).is_err() {
                return 0;
            }
        }
        pet.driver.drive(&pet.model);

        let indices = pet.model.index_buffer().unwrap();
        let texcoords = pet.model.texcoord_buffer().unwrap();
        pet.frame.clear();
        for node in pet.driver.draw_nodes(None).unwrap() {
            let DrawNode::ArtMesh(uid) = *node else {
                return 0;
            };
            let mesh = pet.model.artmeshes().get(uid).unwrap();
            if mesh.id() == "HitArea" || mesh.id().starts_with("D_REF_PT_") {
                continue;
            }
            let Some(drawn) = pet.driver.artmesh_state(uid) else {
                continue;
            };
            if !drawn.visual.visible || drawn.visual.opacity <= 0.0 {
                continue;
            }

            let range = mesh.index_range();
            let offset = mesh.texcoord_offset() as usize;
            for index in &indices[range.start as usize..range.end as usize] {
                let index = *index as usize;
                let point = drawn.vertices[index];
                let uv = texcoords[offset + index];
                pet.frame.extend([
                    point.x,
                    point.y,
                    uv.x,
                    uv.y,
                    drawn.visual.opacity,
                ]);
            }
        }
        pet.frame.len()
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn pet_vertices() -> *const f32 {
    PET.with_borrow(|pet| {
        pet.as_ref().map_or(std::ptr::null(), |pet| pet.frame.as_ptr())
    })
}
